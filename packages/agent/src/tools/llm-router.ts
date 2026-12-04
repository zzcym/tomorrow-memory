/**
 * LLM 路由层：统一调用接口
 *
 * - 主模型：DeepSeek（OpenAI 兼容 API）
 * - fallback 链：DeepSeek → 可配置的 OpenAI 兼容备用 → 抛错
 * - 场景路由：教学类（strong）用推理强模型；分类/简单任务（fast/classify）用快模型
 * - token 计数（字符近似法，不引入 tiktoken 重依赖）与成本统计
 * - 结果缓存：相同输入（含模型/温度）不重复调用
 *
 * 无 API Key 时 hasLlm() 返回 false，调用方应降级到规则/启发式实现。
 */

import { ChatOpenAI, type ChatOpenAICallOptions } from '@langchain/openai';
import type { BaseChatModel } from '@langchain/core/language_models/chat_models';
import { AIMessage, HumanMessage, SystemMessage, type BaseMessage } from '@langchain/core/messages';
import type { Runnable } from '@langchain/core/runnables';
import { trace } from '@opentelemetry/api';
import type { z } from 'zod';

/** OTel tracer：每个 LLM 调用一个 span（agent_name / tokens / latency / cost） */
const tracer = trace.getTracer('llm-router');

export type LlmRole = 'strong' | 'fast' | 'classify';

/**
 * 本地微调模型（工具调用策略）的三态开关。
 *
 *  off    只用云端 API。默认值，行为与引入本地模型之前完全一致。
 *  shadow 云端为主，本地模型并行跑一遍，只记录两边差异，不影响返回结果。
 *         用来在真实流量上验证本地模型，零风险。
 *  local  本地为主；本地调用失败时自动回退云端，保证可用性。
 *
 * 注意：本地模型只接管 {@link LlmRouter.invoke}。
 * 结构化输出（{@link LlmRouter.createStructured}，意图识别用）仍然走云端 ——
 * 本地服务不保证支持 json_schema 约束。
 */
export type LlmLocalMode = 'off' | 'shadow' | 'local';

/** shadow 模式下的一次对比记录 */
export interface ShadowRecord {
  ts: number;
  role: LlmRole;
  /** 两边归一化后是否完全相同 */
  agree: boolean;
  apiMs: number;
  localMs: number;
  /** 本地是否调用成功（服务没起时为 false） */
  localOk: boolean;
  api: string;
  local: string;
}

export interface LlmRouterOptions {
  deepseekApiKey: string;
  deepseekBaseUrl: string;
  /** 备用 OpenAI 兼容端点（可选 fallback） */
  fallbackApiKey?: string;
  fallbackBaseUrl?: string;
  fallbackModel?: string;
  /**
   * 强场景（教学/分析）模型名。
   * 默认 deepseek-chat：V3.x 速度快、成本低，已含推理能力；
   * 如需更强推理可显式设为 deepseek-reasoner（生成更慢、更贵）。
   */
  strongModel?: string;
  /** 是否启用结果缓存（默认 true） */
  enableCache?: boolean;
  /** 本地 SFT 模型的三态开关，默认 off */
  localMode?: LlmLocalMode;
  /** 本地模型的 OpenAI 兼容端点，默认 http://127.0.0.1:8000/v1 */
  localBaseUrl?: string;
  /** 本地模型名，仅用于统计与 span 标签 */
  localModel?: string;
}

export interface LlmCallResult {
  text: string;
  model: string;
  inputTokens: number;
  outputTokens: number;
  cached: boolean;
}

interface UsageRecord {
  model: string;
  inputTokens: number;
  outputTokens: number;
  ts: number;
}

/** DeepSeek 参考价（美元 / 百万 token，2025 定价，仅供成本估算） */
const PRICE_PER_MT_INPUT: Record<string, number> = {
  'deepseek-chat': 0.27,
  'deepseek-reasoner': 0.55,
};
const PRICE_PER_MT_OUTPUT: Record<string, number> = {
  'deepseek-chat': 1.1,
  'deepseek-reasoner': 2.19,
};

/** 单次 LLM 请求超时（ms）：防止挂起的请求占死调用方（SSE/WS） */
const LLM_TIMEOUT_MS = 120_000;
/** 结果缓存与用量记录上限（防长期运行内存无界增长） */
const CACHE_MAX_ENTRIES = 500;
const USAGE_MAX_ENTRIES = 5000;
/** 本地模型超时：比云端短，卡住时尽快回退 */
const LOCAL_TIMEOUT_MS = 30_000;
/** shadow 对比记录上限 */
const SHADOW_MAX_ENTRIES = 500;

/** 字符数近似 token 数（中文约 1 字符/token，英文约 4 字符/token） */
export function estimateTokens(text: string): number {
  const cjk = (text.match(/[\u4e00-\u9fff\u3400-\u4dbf]/g) ?? []).length;
  const other = text.length - cjk;
  return Math.ceil(cjk + other / 4);
}

export class LlmRouter {
  private readonly cache = new Map<string, Promise<LlmCallResult>>();
  private usage: UsageRecord[] = [];
  private readonly enableCache: boolean;
  private readonly localMode: LlmLocalMode;
  private readonly localBaseUrl: string;
  private readonly localModel: string;
  /** shadow 模式的对比记录（环形上限，仅用于评估，不参与业务逻辑） */
  private shadowLog: ShadowRecord[] = [];

  constructor(private readonly options: LlmRouterOptions) {
    this.enableCache = options.enableCache ?? true;
    this.localMode = options.localMode ?? 'off';
    this.localBaseUrl = options.localBaseUrl ?? 'http://127.0.0.1:8000/v1';
    this.localModel = options.localModel ?? 'qwen3-4b-sft';
  }

  get hasLlm(): boolean {
    // local 模式下不依赖云端 key：本地模型自己就能出结果
    if (this.localMode === 'local') return true;
    return this.options.deepseekApiKey.length > 0;
  }

  /** 当前本地模型开关（供健康检查/日志使用） */
  get localStatus(): { mode: LlmLocalMode; baseUrl: string; model: string } {
    return { mode: this.localMode, baseUrl: this.localBaseUrl, model: this.localModel };
  }

  /** 本地模型（OpenAI 兼容端点；本地服务不校验 key，这里给占位值） */
  private createLocalModel(): BaseChatModel<ChatOpenAICallOptions> {
    return new ChatOpenAI({
      apiKey: 'local',
      model: this.localModel,
      temperature: 0,
      maxTokens: 1024,
      timeout: LOCAL_TIMEOUT_MS,
      maxRetries: 0,
      configuration: { baseURL: this.localBaseUrl },
    });
  }

  /** 调用本地模型 */
  private async invokeLocal(
    langMessages: BaseMessage[],
    messages: Array<{ role: 'system' | 'user' | 'assistant'; content: string }>,
  ): Promise<LlmCallResult> {
    const model = this.createLocalModel();
    const out = await model.invoke(langMessages);
    const text = typeof out.content === 'string' ? out.content : JSON.stringify(out.content);
    const inputTokens = estimateTokens(messages.map((m) => m.content).join('\n'));
    const outputTokens = estimateTokens(text);
    this.record({ model: this.localModel, inputTokens, outputTokens, ts: Date.now() });
    return { text, model: this.localModel, inputTokens, outputTokens, cached: false };
  }

  /** 记录一次 shadow 对比（只做评估，不影响返回） */
  private recordShadow(
    role: LlmRole,
    apiText: string,
    local: { text: string; ms: number } | null,
    apiMs: number,
  ): void {
    const norm = (x: string) => x.replace(/\s+/g, ' ').trim();
    this.shadowLog.push({
      ts: Date.now(),
      role,
      agree: local !== null && norm(apiText) === norm(local.text),
      apiMs,
      localMs: local?.ms ?? 0,
      localOk: local !== null,
      api: apiText,
      local: local?.text ?? '',
    });
    if (this.shadowLog.length > SHADOW_MAX_ENTRIES) {
      this.shadowLog = this.shadowLog.slice(-SHADOW_MAX_ENTRIES);
    }
  }

  /**
   * shadow 模式的一致性报告。
   * 用法：跑一批真实请求后调一次，看 agreeRate。
   * 只有两者在多数请求上一致，才值得把 localMode 切成 local。
   */
  getShadowReport(): {
    n: number;
    agree: number;
    agreeRate: number;
    localFailed: number;
    recent: ShadowRecord[];
  } {
    const n = this.shadowLog.length;
    const agree = this.shadowLog.filter((x) => x.agree).length;
    const localFailed = this.shadowLog.filter((x) => !x.localOk).length;
    return {
      n,
      agree,
      agreeRate: n ? agree / n : 0,
      localFailed,
      recent: this.shadowLog.slice(-10),
    };
  }

  /** 创建指定场景的 chat 模型 */
  private createModel(role: LlmRole): BaseChatModel<ChatOpenAICallOptions> {
    if (this.options.deepseekApiKey) {
      // DeepSeek 主模型（strong 默认 deepseek-chat，可配置为 deepseek-reasoner）
      const strongModel = this.options.strongModel ?? 'deepseek-chat';
      return new ChatOpenAI({
        apiKey: this.options.deepseekApiKey,
        model: role === 'strong' ? strongModel : 'deepseek-chat',
        temperature: role === 'classify' ? 0 : 0.7,
        maxTokens: role === 'strong' ? 4096 : 2048,
        timeout: LLM_TIMEOUT_MS,
        maxRetries: 1,
        configuration: {
          baseURL: this.options.deepseekBaseUrl,
        },
      });
    }
    if (this.options.fallbackApiKey) {
      return new ChatOpenAI({
        apiKey: this.options.fallbackApiKey,
        model: this.options.fallbackModel ?? 'gpt-4o-mini',
        temperature: role === 'classify' ? 0 : 0.7,
        maxTokens: role === 'strong' ? 4096 : 2048,
        timeout: LLM_TIMEOUT_MS,
        maxRetries: 1,
        configuration: {
          baseURL: this.options.fallbackBaseUrl ?? 'https://api.openai.com/v1',
        },
      });
    }
    throw new Error('未配置任何 LLM API Key（DEEPSEEK_API_KEY 或 fallback）');
  }

  /** 模型名（用于统计） */
  private modelName(role: LlmRole): string {
    if (this.options.deepseekApiKey) {
      return role === 'strong' ? (this.options.strongModel ?? 'deepseek-chat') : 'deepseek-chat';
    }
    return this.options.fallbackModel ?? 'gpt-4o-mini';
  }

  /**
   * 创建结构化输出 runnable（JSON schema 约束，用于意图识别/教学内容的 structured output）
   * 无 LLM Key 时返回 null，调用方降级。
   */
  createStructured<T>(role: LlmRole, schema: z.ZodType<T>): Runnable | null {
    if (!this.hasLlm && !this.options.fallbackApiKey) return null;
    const model = this.createModel(role);
    if (model instanceof ChatOpenAI) {
      return model.withStructuredOutput(schema);
    }
    return null;
  }

  /**
   * 调用 LLM，返回文本。
   * @param messages 消息列表
   * @param role 场景
   * @param cacheKey 缓存键（相同键命中缓存；默认由 messages+role 派生）
   */
  async invoke(
    messages: Array<{ role: 'system' | 'user' | 'assistant'; content: string }>,
    role: LlmRole = 'classify',
    cacheKey?: string,
  ): Promise<LlmCallResult> {
    const key = cacheKey ?? `${role}|${JSON.stringify(messages)}`;
    if (this.enableCache) {
      const hit = this.cache.get(key);
      if (hit) return hit;
    }

    const run = (async (): Promise<LlmCallResult> => {
      try {
        const result = await this.invokeUncached(messages, role);
        // 只缓存成功结果：失败的 Promise 不入缓存（避免瞬时故障被永久负缓存）
        if (this.enableCache) {
          if (this.cache.size >= CACHE_MAX_ENTRIES) {
            const oldest = this.cache.keys().next().value;
            if (oldest !== undefined) this.cache.delete(oldest);
          }
          const settled = Promise.resolve(result);
          this.cache.set(key, settled);
        }
        return result;
      } catch (err) {
        // 失败即从缓存中移除在途 Promise，后续请求可重试
        this.cache.delete(key);
        throw err instanceof Error ? err : new Error(String(err));
      }
    })();

    // 在途 Promise 先挂到缓存上做单飞去重（并发同 key 只打一次）
    if (this.enableCache) this.cache.set(key, run);
    return run;
  }

  /** 实际发起 LLM 调用（不含缓存逻辑） */
  private async invokeUncached(
    messages: Array<{ role: 'system' | 'user' | 'assistant'; content: string }>,
    role: LlmRole,
  ): Promise<LlmCallResult> {
    const langMessages: BaseMessage[] = messages.map((m) => {
      if (m.role === 'system') return new SystemMessage(m.content);
      if (m.role === 'user') return new HumanMessage(m.content);
      return new AIMessage(m.content);
    });
    // local：本地为主，失败回退云端
    if (this.localMode === 'local') {
      try {
        return await this.invokeLocal(langMessages, messages);
      } catch (err) {
        console.warn(
          `[llm-router] 本地模型不可用，回退云端：${(err as Error).message}`,
        );
        return await this.invokeOnce(langMessages, role, messages);
      }
    }

    // shadow：云端为主，本地并行跑一遍只做记录
    if (this.localMode === 'shadow') {
      const apiStarted = Date.now();
      const localStarted = Date.now();
      const [apiRes, localRes] = await Promise.all([
        this.invokeOnce(langMessages, role, messages),
        this.invokeLocal(langMessages, messages)
          .then((r) => ({ text: r.text, ms: Date.now() - localStarted }))
          .catch(() => null),
      ]);
      this.recordShadow(role, apiRes.text, localRes, Date.now() - apiStarted);
      return apiRes;
    }

    try {
      return await this.invokeOnce(langMessages, role, messages);
    } catch (err) {
      // fallback 链：仅当主模型为 DeepSeek 且配置了备用端点时重试一次
      if (this.options.deepseekApiKey && this.options.fallbackApiKey) {
        const fb = this.createModel(role);
        const fbName = this.options.fallbackModel ?? 'gpt-4o-mini';
        const res = await fb.invoke(langMessages);
        const text = typeof res.content === 'string' ? res.content : JSON.stringify(res.content);
        this.record({ model: fbName, inputTokens: 0, outputTokens: estimateTokens(text), ts: Date.now() });
        return { text, model: fbName, inputTokens: 0, outputTokens: estimateTokens(text), cached: false };
      }
      throw err instanceof Error ? err : new Error(String(err));
    }
  }

  /** 单次模型调用（带 OTel span 与用量记录） */
  private async invokeOnce(
    langMessages: BaseMessage[],
    role: LlmRole,
    messages: Array<{ role: 'system' | 'user' | 'assistant'; content: string }>,
  ): Promise<LlmCallResult> {
    const model = this.createModel(role);
    const modelName = this.modelName(role);
    // OTel 手动 span：记录 agent_name / input_tokens / output_tokens / latency_ms / cost_usd
    const started = Date.now();
    const res = await tracer.startActiveSpan(`llm.${modelName}`, async (span) => {
      span.setAttribute('agent_name', modelName);
      span.setAttribute('llm.role', role);
      try {
        const out = await model.invoke(langMessages);
        const text = typeof out.content === 'string' ? out.content : JSON.stringify(out.content);
        const inputTokens = estimateTokens(messages.map((m) => m.content).join('\n'));
        const outputTokens = estimateTokens(text);
        const costUsd = this.estimateCostUsd(modelName, inputTokens, outputTokens);
        span.setAttributes({
          input_tokens: inputTokens,
          output_tokens: outputTokens,
          latency_ms: Date.now() - started,
          cost_usd: costUsd,
        });
        this.record({ model: modelName, inputTokens, outputTokens, ts: Date.now() });
        return { text, model: modelName, inputTokens, outputTokens, cached: false };
      } catch (err) {
        span.recordException(err as Error);
        throw err;
      } finally {
        span.end();
      }
    });
    return res;
  }

  /** 估算成本（USD），供 span 标签使用 */
  private estimateCostUsd(model: string, inputTokens: number, outputTokens: number): number {
    const pi = PRICE_PER_MT_INPUT[model] ?? 0.3;
    const po = PRICE_PER_MT_OUTPUT[model] ?? 1.2;
    return (inputTokens / 1_000_000) * pi + (outputTokens / 1_000_000) * po;
  }

  private record(u: UsageRecord): void {
    this.usage.push(u);
    // 环形上限：长期运行不无界增长（统计为近似值即可）
    if (this.usage.length > USAGE_MAX_ENTRIES) {
      this.usage = this.usage.slice(-USAGE_MAX_ENTRIES);
    }
  }

  /**
   * 流式调用 LLM：逐 chunk 产出文本增量（用于 SSE / WebSocket 打字机效果）
   * 无 Key 时抛错，调用方应降级。
   */
  async *invokeStream(
    messages: Array<{ role: 'system' | 'user' | 'assistant'; content: string }>,
    role: LlmRole = 'fast',
  ): AsyncGenerator<string, void, unknown> {
    const model = this.createModel(role);
    const modelName = this.modelName(role);
    const langMessages: BaseMessage[] = messages.map((m) => {
      if (m.role === 'system') return new SystemMessage(m.content);
      if (m.role === 'user') return new HumanMessage(m.content);
      return new AIMessage(m.content);
    });
    const started = Date.now();
    // 流式调用同样打 span（在 generator 完成时写入统计）
    const span = tracer.startSpan(`llm.stream.${modelName}`, {
      attributes: { agent_name: modelName, 'llm.role': role },
    });
    let full = '';
    try {
      const stream = await model.stream(langMessages);
      for await (const chunk of stream) {
        const text = typeof chunk.content === 'string' ? chunk.content : '';
        if (text) {
          full += text;
          yield text;
        }
      }
      const outputTokens = estimateTokens(full);
      span.setAttributes({
        input_tokens: 0,
        output_tokens: outputTokens,
        latency_ms: Date.now() - started,
        cost_usd: this.estimateCostUsd(modelName, 0, outputTokens),
      });
      this.record({ model: modelName, inputTokens: 0, outputTokens, ts: Date.now() });
    } catch (err) {
      span.recordException(err as Error);
      throw err;
    } finally {
      span.end();
    }
  }

  /** 累计 token 与估算成本（USD） */
  stats(): { calls: number; inputTokens: number; outputTokens: number; costUsd: number } {
    let input = 0;
    let output = 0;
    let cost = 0;
    for (const u of this.usage) {
      input += u.inputTokens;
      output += u.outputTokens;
      const pi = PRICE_PER_MT_INPUT[u.model] ?? 0.3;
      const po = PRICE_PER_MT_OUTPUT[u.model] ?? 1.2;
      cost += (u.inputTokens / 1_000_000) * pi + (u.outputTokens / 1_000_000) * po;
    }
    return { calls: this.usage.length, inputTokens: input, outputTokens: output, costUsd: cost };
  }

  /** 清空调用缓存（不影响累计统计） */
  clearCache(): void {
    this.cache.clear();
  }
}

export type { BaseChatModel };

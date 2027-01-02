"""Capability-gated thinking parameter construction for the three protocol branches.

Covers the maximum-compatibility policy from issue #211: every model family
only receives thinking parameters documented as supported; unverified
combinations are never sent (prefer a silent no-op over a provider 400).

The "off" level has been retired — thinking is always enabled, only the
intensity (low/medium/high/max) varies.
"""

from src.infra.llm.client import LLMClient
from src.infra.llm.thinking import model_supports_thinking

_BUDGETS = {"low": 1024, "medium": 8192, "high": 32768, "max": 65536}
ENABLED = lambda level: {"type": "enabled", "level": level, "budget_tokens": _BUDGETS[level]}  # noqa: E731


def _openai_model(provider: str, model_name: str, thinking: dict | None):
    return LLMClient._create_model(
        provider,
        model_name,
        temperature=0.7,
        api_key="sk-test",
        thinking=thinking,
    )


def _anthropic_model(
    model_name: str,
    thinking: dict | None,
    temperature: float = 0.7,
    provider: str = "anthropic",
):
    return LLMClient._create_model(
        provider,
        model_name,
        temperature=temperature,
        api_key="sk-test",
        thinking=thinking,
    )


def _google_model(model_name: str, thinking: dict | None):
    return LLMClient._create_model(
        "google",
        model_name,
        temperature=0.7,
        api_key="sk-test",
        thinking=thinking,
    )


# ── OpenAI provider ──────────────────────────────────────────────────────


def test_openai_gpt6_receives_effort_per_level() -> None:
    # gpt-6 系与 gpt-5 同为 reasoning_effort 家族（曾漏配导致强度控件隐藏）；
    # 且原生支持 max 档（gpt-5 只到 high）——Astra 不支持 none、始终思考
    for level, expected in [
        ("low", "low"),
        ("medium", "medium"),
        ("high", "high"),
        ("max", "max"),
    ]:
        model = _openai_model("openai", "gpt-6-astra", ENABLED(level))
        assert model.reasoning_effort == expected


def test_openai_reasoning_models_receive_effort_per_level() -> None:
    for level, expected in [
        ("low", "low"),
        ("medium", "medium"),
        ("high", "high"),
        ("max", "high"),
    ]:
        model = _openai_model("openai", "gpt-5.5", ENABLED(level))
        assert model.reasoning_effort == expected


def test_openai_non_reasoning_models_never_receive_effort() -> None:
    for model_name in ("gpt-4o", "gpt-4o-mini", "gpt-4.1"):
        model = _openai_model("openai", model_name, ENABLED("high"))
        assert model.reasoning_effort is None, model_name


def test_openai_chat_latest_variants_receive_no_effort() -> None:
    model = _openai_model("openai", "gpt-5.1-chat-latest", ENABLED("low"))
    assert model.reasoning_effort is None


# ── xAI provider (grok) ──────────────────────────────────────────────────


def test_xai_grok46_receives_effort_per_level() -> None:
    for level, expected in [("low", "low"), ("medium", "medium"), ("high", "high")]:
        model = _openai_model("xai", "grok-4.6", ENABLED(level))
        assert model.reasoning_effort == expected
    model = _openai_model("xai", "grok-4.6", ENABLED("max"))
    assert model.reasoning_effort == "xhigh"


def test_xai_grok45_has_no_xhigh() -> None:
    model = _openai_model("xai", "grok-4.5", ENABLED("max"))
    assert model.reasoning_effort == "high"


def test_xai_older_grok_models_receive_nothing() -> None:
    model = _openai_model("xai", "grok-3-mini", ENABLED("high"))
    assert model.reasoning_effort is None


def test_xai_dated_alias_is_not_misread_as_47() -> None:
    # 回归：grok-4-0709-beta 的日期后缀曾被吞成次版本号 (4,709)，max 档误发 xhigh
    model = _openai_model("xai", "grok-4-0709-beta", ENABLED("max"))
    assert model.reasoning_effort == "high"


def test_xai_non_reasoning_variant_excluded() -> None:
    model = _openai_model("xai", "grok-4-fast-non-reasoning", ENABLED("low"))
    assert model.reasoning_effort is None


def test_openai_o1_family_not_supported() -> None:
    # o1-preview/o1-mini 不支持 reasoning_effort（发送即 400），o1 已退役 → 整族不发送
    for model_name in ("o1", "o1-mini", "o1-preview"):
        model = _openai_model("openai", model_name, ENABLED("low"))
        assert model.reasoning_effort is None, model_name


# ── zhipu provider (GLM) ─────────────────────────────────────────────────


def test_zhipu_glm4_receives_thinking_body() -> None:
    model = _openai_model("zhipu", "glm-4.6", ENABLED("low"))
    assert model.extra_body["thinking"] == {"type": "enabled"}
    model = _openai_model("zhipu", "glm-4.5-air", ENABLED("high"))
    assert model.extra_body["thinking"] == {"type": "enabled"}


def test_zhipu_glm5_receives_enabled_thinking() -> None:
    model = _openai_model("zhipu", "glm-5.3", ENABLED("medium"))
    assert model.extra_body["thinking"] == {"type": "enabled"}


def test_zhipu_thinking_models_disabled_omits_thinking_body() -> None:
    # 智谱思考系不接受关闭思考（官方 400 [1210]：该模型始终思考，请使用
    # low/high/max）；disabled 调用方（如后台记忆提取）必须省略 thinking body，
    # 与 reasoning_effort 路径的 disabled→omit 策略一致，让模型走默认思考。
    for model_name in ("glm-5.3", "glm-4.6"):
        model = _openai_model("zhipu", model_name, {"type": "disabled"})
        assert "thinking" not in (model.extra_body or {}), model_name
        assert model.reasoning_effort is None, model_name


def test_glm53_effort_reaches_openai_and_anthropic_payloads() -> None:
    from langchain_core.messages import HumanMessage

    for name in ("glm-5.3", "glm-5.3-flash", "glm-5.3-flash[1m]"):
        for level, expected in (
            ("low", "low"),
            ("medium", "high"),
            ("high", "high"),
            ("max", "max"),
        ):
            for provider in ("zhipu", "openai", "siliconflow"):
                model = _openai_model(provider, name, ENABLED(level))
                payload = model._get_request_payload([HumanMessage(content="payload only")])
                assert payload["reasoning_effort"] == expected, (provider, name, level)
                assert model.extra_body["thinking"] == {"type": "enabled"}
            model = _anthropic_model(name, ENABLED(level), provider="zai")
            payload = model._get_request_payload([HumanMessage(content="payload only")])
            assert payload["output_config"]["effort"] == expected, (name, level)
            assert model.temperature == 0.7


def test_glm52_effort_folds_low_to_high_without_affecting_legacy_models() -> None:
    for level, expected in (("low", "high"), ("medium", "high"), ("high", "high"), ("max", "max")):
        assert _openai_model("zhipu", "glm-5.2", ENABLED(level)).reasoning_effort == expected
        assert (
            _anthropic_model("glm-5.2", ENABLED(level), provider="zai").reasoning_effort == expected
        )
    for name in ("glm-5", "glm-5.1", "glm-4.6", "glm-5.20", "glm-5.30"):
        assert _openai_model("zhipu", name, ENABLED("low")).reasoning_effort is None
        assert _anthropic_model(name, ENABLED("low"), provider="zai").reasoning_effort is None


def test_glm_effort_preserves_unconfigured_provider_defaults() -> None:
    for name in ("glm-5.2", "glm-5.3", "glm-5.3-flash"):
        for thinking in (None, {"type": "enabled"}):
            assert _openai_model("zhipu", name, thinking).reasoning_effort is None
            assert _anthropic_model(name, thinking, provider="zai").reasoning_effort is None


def test_glm53_effort_reaches_responses_without_chat_thinking_body() -> None:
    from langchain_core.messages import HumanMessage

    model = LLMClient._create_model(
        "zhipu", "glm-5.3", api_key="sk-test", thinking=ENABLED("low"), api_format="responses"
    )
    payload = model._get_request_payload([HumanMessage(content="payload only")])
    assert payload["reasoning"]["effort"] == "low"
    assert "thinking" not in (model.extra_body or {})


def test_zhipu_thinking_never_rides_model_kwargs() -> None:
    # 回归：model_kwargs 会被 langchain-openai 平铺为 create() 顶层 kwarg，
    # openai SDK 严格签名下未知参数直接 TypeError；必须走 extra_body 并入请求体
    model = _openai_model("zhipu", "glm-5.3", ENABLED("medium"))
    assert "thinking" not in model.model_kwargs


def test_zhipu_legacy_models_receive_nothing() -> None:
    model = _openai_model("zhipu", "chatglm-3-turbo", ENABLED("low"))
    assert not (model.extra_body or {})
    assert model.reasoning_effort is None


def test_zhipu_glm47_receives_documented_thinking_body() -> None:
    model = _openai_model("zhipu", "glm-4.7", ENABLED("low"))
    assert model.extra_body["thinking"] == {"type": "enabled"}


def test_zhipu_body_sent_to_openai_protocol_glm_hosting() -> None:
    # 用户指示：全部供应商支持——第三方中转托管的 GLM 也发 thinking body（中转透传）
    for provider in ("zhipu", "openai", "deepseek", "siliconflow"):
        model = _openai_model(provider, "glm-4.6", ENABLED("low"))
        assert model.extra_body["thinking"] == {"type": "enabled"}, provider


def test_zhipu_does_not_receive_openai_cache_extensions() -> None:
    model = _openai_model("zhipu", "glm-4.6", ENABLED("low"))
    assert "prompt_cache_key" not in (model.extra_body or {})
    assert "prompt_cache_retention" not in (model.extra_body or {})


# ── other OpenAI-compatible providers keep current behaviour ────────────


def test_other_openai_protocol_providers_receive_no_thinking_params() -> None:
    for provider, model_name in (("deepseek", "deepseek-chat"), ("qwen", "qwen-max")):
        model = _openai_model(provider, model_name, ENABLED("medium"))
        assert model.reasoning_effort is None
        assert "thinking" not in model.model_kwargs


# ── Anthropic protocol branch ────────────────────────────────────────────


def test_claude_3_5_receives_no_thinking_params() -> None:
    model = _anthropic_model("claude-3-5-sonnet-latest", ENABLED("high"))
    assert model.thinking is None
    assert model.reasoning_effort is None


def test_claude_manual_era_receives_thinking_and_budget() -> None:
    for model_name in ("claude-opus-4-1-20250805", "claude-sonnet-4-5", "claude-3-7-sonnet-latest"):
        model = _anthropic_model(model_name, ENABLED("medium"))
        assert model.thinking == {"type": "enabled", "budget_tokens": 8192}, model_name
        assert model.reasoning_effort is None
        # manual thinking rejects any temperature other than 1
        assert model.temperature == 1.0, model_name


def test_claude_dated_ids_resolve_to_manual_era() -> None:
    # 回归：日期后缀（20250514）曾被正则吞成次版本号，导致 Claude 4 被误判
    # 进 effort era（发 output_config.effort 而不发 manual thinking）
    for model_name in (
        "claude-opus-4-20250514",
        "claude-sonnet-4-20250514",
        "claude-opus-4-0-20250514",
    ):
        model = _anthropic_model(model_name, ENABLED("medium"))
        assert model.thinking == {"type": "enabled", "budget_tokens": 8192}, model_name
        assert model.reasoning_effort is None, model_name


def test_claude_4_6_gap_sends_nothing() -> None:
    model = _anthropic_model("claude-opus-4-6", ENABLED("medium"))
    assert model.thinking is None
    assert model.reasoning_effort is None


def test_claude_effort_era_receives_effort_only() -> None:
    for model_name in (
        "claude-opus-5",
        "claude-sonnet-5",
        "claude-opus-4-7",
        "claude-opus-5-5",
        "claude-fable-5-2",
    ):
        model = _anthropic_model(model_name, ENABLED("low"))
        assert model.thinking is None, model_name
        assert model.reasoning_effort == "low", model_name
        # newest models reject non-default sampling parameters; omitting the
        # field equals the default (1.0) and is the only form CC-Max style
        # relays accept, so the field must not be sent at all
        assert model.temperature is None, model_name


def test_claude_effort_era_omits_temperature_for_relay_gateways() -> None:
    # CC Max 池类中转（luban 网关）对 temperature 字段本身即 400
    # （"`temperature` is deprecated for this model"），即使默认值 1.0 也不行；
    # 官方对省略等价默认 1.0 —— effort 时代一律省略，调用方温度不得透传。
    for temperature in (None, 0.7, 0.1):
        for model_name in ("claude-opus-5-5", "claude-fable-5-2", "claude-sonnet-5"):
            model = _anthropic_model(model_name, ENABLED("medium"), temperature=temperature)
            assert model.temperature is None, (model_name, temperature)
            assert model.reasoning_effort == "medium", model_name


def test_claude_effort_era_max_maps_to_high() -> None:
    model = _anthropic_model("claude-opus-5", ENABLED("max"))
    assert model.reasoning_effort == "high"


def test_anthropic_without_thinking_new_claude_omits_temperature() -> None:
    # #1218：4.7+/5 系拒绝非默认采样参数——未配置思考的辅助调用
    # （标题生成/记忆压缩等传 0.1/0.3）不得透传；回落方式为完全省略字段
    # （等价默认 1.0，且 CC Max 池类中转对 temperature 字段本身即 400）
    for model_name in ("claude-opus-5", "claude-sonnet-5", "claude-opus-4-7"):
        model = _anthropic_model(model_name, None)
        assert model.thinking is None, model_name
        assert model.reasoning_effort is None, model_name
        assert model.temperature is None, model_name


def test_anthropic_without_thinking_old_models_keep_caller_temperature() -> None:
    # 老家族及第三方模型无思考时不注入参数，调用方 temperature 原样保留
    for model_name in (
        "claude-3-5-sonnet-latest",
        "claude-opus-4-1-20250805",
        "claude-sonnet-4-5",
        "claude-opus-4-6",
        "kimi-k2-instruct",
    ):
        model = _anthropic_model(model_name, None)
        assert model.thinking is None, model_name
        assert model.reasoning_effort is None, model_name
        assert model.temperature == 0.7, model_name


def test_anthropic_protocol_third_party_models_receive_nothing() -> None:
    for model_name in ("kimi-k2-instruct", "minimax-m2"):
        model = _anthropic_model(model_name, ENABLED("high"))
        assert model.thinking is None, model_name
        assert model.reasoning_effort is None, model_name


# ── GLM on Anthropic-protocol providers (zai) ────────────────────────────


def test_zai_glm_receives_thinking_enabled() -> None:
    # Explicit low effort must survive the Anthropic compatibility endpoint.
    model = _anthropic_model("glm-5.3", ENABLED("low"), provider="zai")
    assert model.thinking == {"type": "enabled", "budget_tokens": 1024}
    assert model.reasoning_effort == "low"
    assert model.temperature == 0.7


def test_zai_glm_max_level_maps_to_max_budget() -> None:
    model = _anthropic_model("glm-4.6", ENABLED("max"), provider="zai")
    assert model.thinking == {"type": "enabled", "budget_tokens": 65536}


def test_zai_glm_without_thinking_config_sends_nothing() -> None:
    # 未配置思考的辅助调用方保持原行为
    model = _anthropic_model("glm-5.3", None, provider="zai")
    assert model.thinking is None
    assert model.reasoning_effort is None


def test_zai_legacy_and_unverified_glm_receive_nothing() -> None:
    for model_name in ("chatglm-3-turbo", "glm-4-plus"):
        model = _anthropic_model(model_name, ENABLED("low"), provider="zai")
        assert model.thinking is None, model_name


# ── Google protocol branch ───────────────────────────────────────────────


def test_gemini_2_5_receives_thinking_level_per_level() -> None:
    for level, expected in [
        ("low", "low"),
        ("medium", "medium"),
        ("high", "high"),
        ("max", "high"),
    ]:
        model = _google_model("gemini-2.5-flash", ENABLED(level))
        assert model.reasoning_effort == expected


def test_gemini_without_thinking_config_keeps_current_behaviour() -> None:
    # 未配置思考的调用方（标题生成/推荐/记忆压缩等）不应被注入任何思考参数
    model = _google_model("gemini-2.5-flash", None)
    assert model.reasoning_effort is None


def test_gemini_newer_families_supported() -> None:
    model = _google_model("gemini-3-pro-preview", ENABLED("low"))
    assert model.reasoning_effort == "low"


def test_gemini_old_models_receive_nothing() -> None:
    for model_name in (
        "gemini-2.0-flash",
        "gemini-1.5-pro",
        "gemma-3-27b-it",
        "gemini-flash-latest",
    ):
        model = _google_model(model_name, ENABLED("high"))
        assert model.reasoning_effort is None, model_name


def test_gemini_2_5_lite_variant_supported() -> None:
    model = _google_model("gemini-2.5-flash-lite", ENABLED("low"))
    assert model.reasoning_effort == "low"


# ── capability predicate (drives frontend control visibility) ────────────


def test_model_supports_thinking_openai_families() -> None:
    assert model_supports_thinking("openai", "gpt-6-astra") is True
    assert model_supports_thinking("openai", "gpt-5.5") is True
    assert model_supports_thinking("openai", "o3-mini") is True
    assert model_supports_thinking("openai", "o4-mini-high") is True
    assert model_supports_thinking("xai", "grok-4.6") is True
    assert model_supports_thinking("xai", "grok-4-fast") is True


def test_model_supports_thinking_openai_exclusions() -> None:
    assert model_supports_thinking("openai", "gpt-4o") is False
    assert model_supports_thinking("openai", "gpt-4.1") is False
    assert model_supports_thinking("openai", "o1") is False
    assert model_supports_thinking("openai", "gpt-5.1-chat-latest") is False
    assert model_supports_thinking("openai", "gpt-6-chat-latest") is False
    assert model_supports_thinking("xai", "grok-4-fast-non-reasoning") is False
    assert model_supports_thinking("xai", "grok-3") is False


def test_model_supports_thinking_zhipu() -> None:
    assert model_supports_thinking("zhipu", "glm-4.6") is True
    assert model_supports_thinking("zhipu", "glm-4.5-air") is True
    assert model_supports_thinking("zhipu", "glm-5.3") is True
    assert model_supports_thinking("zhipu", "glm-4.7") is True
    assert model_supports_thinking("zhipu", "chatglm-3-turbo") is False
    # 第三方中转托管的 GLM 同样下发思考体（用户指示：全部供应商支持）
    assert model_supports_thinking("openai", "glm-4.6") is True
    assert model_supports_thinking("deepseek", "glm-4.6") is True


def test_model_supports_thinking_zai_anthropic_protocol() -> None:
    # zai 渠道（anthropic 协议路由）的 GLM 思考系支持
    assert model_supports_thinking("zai", "glm-5.3") is True
    assert model_supports_thinking("zai", "glm-5.2") is True
    assert model_supports_thinking("zai", "glm-4.6") is True
    assert model_supports_thinking("zai", "glm-4.5-air") is True
    assert model_supports_thinking("zai", "glm-4.7") is True
    assert model_supports_thinking("zai", "chatglm-3-turbo") is False


def test_model_supports_thinking_anthropic() -> None:
    # manual era (3.7~4.5) 与 effort era (4.7+/5) 都支持
    assert model_supports_thinking("anthropic", "claude-3-7-sonnet-latest") is True
    assert model_supports_thinking("anthropic", "claude-sonnet-4-5") is True
    assert model_supports_thinking("anthropic", "claude-opus-4-7") is True
    assert model_supports_thinking("anthropic", "claude-opus-5") is True


def test_model_supports_thinking_anthropic_exclusions() -> None:
    assert model_supports_thinking("anthropic", "claude-3-5-sonnet-latest") is False
    # 4.6 空档：无已核实组合，不发
    assert model_supports_thinking("anthropic", "claude-opus-4-6") is False
    # Anthropic 协议上的第三方模型（无 claude 前缀）
    assert model_supports_thinking("kimi", "kimi-k2-instruct") is False
    assert model_supports_thinking("minimax", "minimax-m2") is False


def test_model_supports_thinking_google() -> None:
    assert model_supports_thinking("google", "gemini-2.5-flash") is True
    assert model_supports_thinking("google", "gemini-2.5-flash-lite") is True
    assert model_supports_thinking("google", "gemini-3-pro-preview") is True
    assert model_supports_thinking("google", "gemini-2.0-flash") is False
    assert model_supports_thinking("google", "gemini-1.5-pro") is False
    assert model_supports_thinking("google", "gemma-3-27b-it") is False


def test_model_supports_thinking_other_openai_compatible() -> None:
    assert model_supports_thinking("deepseek", "deepseek-chat") is False
    assert model_supports_thinking("deepseek", "deepseek-reasoner") is False
    assert model_supports_thinking("qwen", "qwen-max") is False
    assert model_supports_thinking("moonshot", "kimi-k2") is False
    assert model_supports_thinking("ollama", "llama3") is False


def test_model_supports_thinking_strips_provider_prefix() -> None:
    # get_model 会剥掉 "provider/model" 前缀，谓词须与之一致
    assert model_supports_thinking("openai", "openai/gpt-5.5") is True
    assert model_supports_thinking("anthropic", "anthropic/claude-opus-5") is True
    assert model_supports_thinking("google", "google/gemini-2.5-flash") is True


def test_model_supports_thinking_infers_provider_when_missing() -> None:
    # 存储层 provider 缺失时按模型名前缀推断（与 _parse_provider 一致）
    assert model_supports_thinking(None, "glm-4.6") is True
    assert model_supports_thinking(None, "gpt-5.5") is True
    assert model_supports_thinking(None, "claude-opus-5") is True
    assert model_supports_thinking(None, "gemini-2.5-flash") is True
    assert model_supports_thinking(None, "deepseek-chat") is False


def test_model_supports_thinking_explicit_provider_wins() -> None:
    # 显式 provider 优先于 value 前缀：google 渠道托管的 glm 走 Gemini 门控（不匹配）
    assert model_supports_thinking("google", "zhipu/glm-4.6") is False


def test_deepseek_v4_receives_effort_with_medium_folded_to_high() -> None:
    # 官方 Thinking Mode：low/high/max 三档，无 medium（并入 high）
    for level, expected in [
        ("low", "low"),
        ("medium", "high"),
        ("high", "high"),
        ("max", "max"),
    ]:
        model = _openai_model("deepseek", "deepseek-flash", ENABLED(level))
        assert model.reasoning_effort == expected, level
    model = _openai_model("deepseek", "deepseek-v4-pro", ENABLED("max"))
    assert model.reasoning_effort == "max"


def test_deepseek_legacy_families_receive_no_effort() -> None:
    for name in ("deepseek-chat", "deepseek-r1", "deepseek-v3"):
        model = _openai_model("deepseek", name, ENABLED("high"))
        assert model.reasoning_effort is None, name


def test_model_supports_thinking_deepseek_families() -> None:
    assert model_supports_thinking("deepseek", "deepseek-flash") is True
    assert model_supports_thinking("deepseek", "deepseek-v4-pro") is True
    assert model_supports_thinking("deepseek", "deepseek-chat") is False


def test_disabled_thinking_explicitly_disables_glm_across_protocols() -> None:
    from langchain_core.messages import HumanMessage

    disabled = {"type": "disabled"}
    # 智谱思考系不接受关闭思考（官方 400 [1210]：该模型始终思考，不支持关闭
    # 思考；请使用 low/high/max）——zai Anthropic 兼容端点保留显式 disabled，
    # 智谱官方 chat 端点改为省略 thinking body，让模型走默认思考。
    for name in ("glm-5.3", "glm-5.3-flash", "glm-4.6"):
        zai_model = _anthropic_model(name, disabled, provider="zai")
        payload = zai_model._get_request_payload([HumanMessage(content="extract json")])
        assert payload["thinking"] == {"type": "disabled"}, name
        assert "output_config" not in payload
        assert zai_model.temperature == 0.7

        openai_model = _openai_model("zhipu", name, disabled)
        assert "thinking" not in (openai_model.extra_body or {}), name
        assert openai_model.reasoning_effort is None


def test_disabled_thinking_minimizes_or_omits_other_families_safely() -> None:
    disabled = {"type": "disabled"}

    # Claude 3.7-4.5: omit thinking and keep caller temperature
    manual_claude = _anthropic_model("claude-sonnet-4-5", disabled, temperature=0.1)
    assert manual_claude.thinking is None
    assert manual_claude.temperature == 0.1

    # Claude 4.7+/5: omit temperature and use lowest supported effort
    effort_claude = _anthropic_model("claude-opus-5", disabled, temperature=0.1)
    assert effort_claude.thinking is None
    assert effort_claude.reasoning_effort == "low"
    assert effort_claude.temperature is None

    # OpenAI / xAI / DeepSeek V4 / Gemini 2.5+: lowest supported effort
    assert _openai_model("openai", "gpt-5.5", disabled).reasoning_effort == "low"
    assert _openai_model("xai", "grok-4.6", disabled).reasoning_effort == "low"
    assert _openai_model("deepseek", "deepseek-v4-pro", disabled).reasoning_effort == "low"
    assert _google_model("gemini-2.5-flash", disabled).thinking_level == "low"
    assert _anthropic_model("deepseek-v4-pro", disabled, provider="anthropic").thinking is None

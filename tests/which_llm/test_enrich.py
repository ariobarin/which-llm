import pytest

import enrich


def _row(timestamp, value="same", slug="model"):
    return {
        "snapshot_updated_at_utc": timestamp,
        "slug": slug,
        "value": value,
        "openrouter_slug": "provider/model",
    }


def test_older_identical_snapshot_keeps_newer_tracked_timestamp():
    current = [_row("2026-07-12T03:54:05Z")]
    previous = [_row("2026-07-12T03:54:10Z")]

    assert enrich.enforce_snapshot_monotonicity(current, previous) is True
    assert current[0]["snapshot_updated_at_utc"] == "2026-07-12T03:54:10Z"


def test_older_changed_snapshot_is_rejected():
    current = [_row("2026-07-12T03:54:05Z", value="changed")]
    previous = [_row("2026-07-12T03:54:10Z")]

    with pytest.raises(RuntimeError, match="refusing changed snapshot"):
        enrich.enforce_snapshot_monotonicity(current, previous)


def test_newer_snapshot_timestamp_is_preserved():
    current = [_row("2026-07-12T03:55:00Z")]
    previous = [_row("2026-07-12T03:54:10Z")]

    assert enrich.enforce_snapshot_monotonicity(current, previous) is False
    assert current[0]["snapshot_updated_at_utc"] == "2026-07-12T03:55:00Z"


def test_older_identical_snapshot_restores_tracked_row_order():
    current = [
        _row("2026-07-12T03:54:05Z", slug="second"),
        _row("2026-07-12T03:54:05Z", slug="first"),
    ]
    previous = [
        _row("2026-07-12T03:54:10Z", slug="first"),
        _row("2026-07-12T03:54:10Z", slug="second"),
    ]

    assert enrich.enforce_snapshot_monotonicity(current, previous) is True
    assert [row["slug"] for row in current] == ["first", "second"]


@pytest.mark.parametrize(
    "current",
    [
        [_row("2026-07-12T03:54:05Z", slug="")],
        [
            _row("2026-07-12T03:54:05Z", slug="duplicate"),
            _row("2026-07-12T03:54:05Z", slug="duplicate"),
        ],
    ],
)
def test_older_snapshot_rejects_blank_or_duplicate_slugs(current):
    previous = [_row("2026-07-12T03:54:10Z")]

    with pytest.raises(RuntimeError, match="unique slugs"):
        enrich.enforce_snapshot_monotonicity(current, previous)


def test_newer_snapshot_rejects_duplicate_slugs():
    current = [
        _row("2026-07-12T03:55:00Z", slug="duplicate"),
        _row("2026-07-12T03:55:00Z", slug="duplicate"),
    ]
    previous = [_row("2026-07-12T03:54:10Z")]

    with pytest.raises(RuntimeError, match="unique slugs"):
        enrich.enforce_snapshot_monotonicity(current, previous)


def test_first_snapshot_rejects_blank_slug():
    with pytest.raises(RuntimeError, match="unique slugs"):
        enrich.enforce_snapshot_monotonicity(
            [_row("2026-07-12T03:55:00Z", slug="")],
            [],
        )


@pytest.mark.parametrize("timestamp", ["not-a-time", "2026-07-12T03:55:00"])
def test_snapshot_rejects_invalid_or_naive_timestamp(timestamp):
    with pytest.raises(RuntimeError, match="snapshot source timestamp"):
        enrich.enforce_snapshot_monotonicity([_row(timestamp)], [])


def test_equivalent_timezone_offsets_compare_as_the_same_instant():
    current = [_row("2026-07-11T23:54:10-04:00")]
    previous = [_row("2026-07-12T03:54:10Z")]

    assert enrich.enforce_snapshot_monotonicity(current, previous) is False


def _or(model_id: str, name: str, canonical_slug: str = "") -> dict:
    return {
        "id": model_id,
        "name": name,
        "canonical_slug": canonical_slug or model_id.split(":")[0],
    }


def _match_slugs(aa_row: dict, or_models: list[dict]) -> tuple[str, str]:
    idx = enrich.build_or_index(or_models)
    return enrich.select_or_slugs(enrich.match_aa_to_or(aa_row, idx))


def test_matches_persistent_and_compound_effort_variants():
    catalog = [
        _or("openai/gpt-6.3-astra", "OpenAI: GPT-6.3 Astra", "openai/gpt-6.3-astra-20261211"),
        _or("openai/gpt-6.3-astra:batch", "OpenAI: GPT-6.3 Astra (batch)", "openai/gpt-6.3-astra-20261211"),
        _or("anthropic/claude-sonnet-4.6", "Anthropic: Claude Sonnet 4.6", "anthropic/claude-4.6-sonnet-20260217"),
    ]
    assert _match_slugs(
        {"slug": "gpt-6-3-astra-persistent", "release_slug": "gpt-6-3-astra", "name": "GPT-6.3 Astra (Persistent)"},
        catalog,
    ) == ("openai/gpt-6.3-astra", "")
    assert _match_slugs(
        {
            "slug": "claude-sonnet-4-6-non-reasoning-low-effort",
            "release_slug": "claude-sonnet-4-6",
            "name": "Claude Sonnet 4.6 (Non-reasoning, Low)",
        },
        catalog,
    ) == ("anthropic/claude-sonnet-4.6", "")


def test_recovers_free_variant_when_or_name_carries_free_tag():
    catalog = [
        _or("google/gemma-4-31b-it", "Google: Gemma 4 31B", "google/gemma-4-31b-it-20260402"),
        _or("google/gemma-4-31b-it:free", "Google: Gemma 4 31B (free)", "google/gemma-4-31b-it-20260402"),
        _or("google/gemma-4-31b-it:tee", "Google: Gemma 4 31B (TEE)", "google/gemma-4-31b-it-20260402"),
    ]
    assert _match_slugs(
        {"slug": "gemma-4-31b", "name": "Gemma 4 31B (Reasoning)"},
        catalog,
    ) == ("google/gemma-4-31b-it", "google/gemma-4-31b-it:free")


def test_dated_display_name_wins_over_older_undated_slug():
    catalog = [
        _or("deepseek/deepseek-v4.1-flash", "DeepSeek: DeepSeek V4.1 Flash", "deepseek/deepseek-v4.1-flash-20260910"),
        _or("deepseek/deepseek-v4.1-flash-1214", "DeepSeek: DeepSeek V4.1 Flash 1214", "deepseek/deepseek-v4.1-flash-20261214"),
        _or("deepseek/deepseek-v4-pro", "DeepSeek: DeepSeek V4 Pro 0423", "deepseek/deepseek-v4-pro-20260423"),
        _or("deepseek/deepseek-v4-pro-0813", "DeepSeek: DeepSeek V4 Pro 0813", "deepseek/deepseek-v4-pro-20260813"),
    ]
    assert _match_slugs(
        {"slug": "deepseek-v4-1-flash", "name": "DeepSeek V4.1 Flash 1214 (Max)", "release_date": "2026-12-14"},
        catalog,
    ) == ("deepseek/deepseek-v4.1-flash-1214", "")
    assert _match_slugs(
        {"slug": "deepseek-v4-pro", "name": "DeepSeek V4 Pro 0813 (Max)", "release_date": "2026-08-13"},
        catalog,
    ) == ("deepseek/deepseek-v4-pro-0813", "")


def test_version_zero_and_v1_normalization_never_crosses_versions():
    catalog = [
        _or("amazon/nova-2-lite-v1", "Amazon: Nova 2 Lite"),
        _or("amazon/nova-micro-v1", "Amazon: Nova Micro 1.0"),
        _or("amazon/nova-pro-v1", "Amazon: Nova Pro 1.0"),
    ]
    assert _match_slugs(
        {"slug": "nova-2-0-lite-reasoning-medium", "release_slug": "nova-2-0-lite", "name": "Nova 2.0 Lite (Medium)"},
        catalog,
    ) == ("amazon/nova-2-lite-v1", "")
    assert _match_slugs({"slug": "nova-micro", "name": "Nova Micro"}, catalog) == ("amazon/nova-micro-v1", "")
    # Negative guards: Nova 2.0 Pro must NEVER match Nova Pro 1.0; Nova 2.0 Omni must NEVER match Nova 2 Lite
    assert _match_slugs(
        {"slug": "nova-2-0-pro", "release_slug": "nova-2-0-pro-preview", "name": "Nova 2.0 Pro Preview (Non-reasoning)"},
        catalog,
    ) == ("", "")
    assert _match_slugs(
        {"slug": "nova-2-0-omni", "release_slug": "nova-2-0-omni", "name": "Nova 2.0 Omni (Non-reasoning)"},
        catalog,
    ) == ("", "")


def test_yymm_dated_or_snapshot_requires_matching_release_month():
    catalog = [
        _or("mistralai/ministral-14b-2512", "Mistral: Ministral 3 14B 2512"),
        _or("mistralai/pixtral-large-2502", "Mistral: Pixtral Large 2502"),
        _or("qwen/qwen3.8-max-0902", "Qwen: Qwen3.8 Max (0902)", "qwen/qwen3.8-max-20260902"),
    ]
    assert _match_slugs(
        {"slug": "ministral-3-14b", "name": "Ministral 3 14B", "release_date": "2025-12-02"},
        catalog,
    ) == ("mistralai/ministral-14b-2512", "")
    # Negative guards: mismatched release dates or explicit older date tags must NOT match
    assert _match_slugs(
        {"slug": "pixtral-large-2411", "name": "Pixtral Large", "release_date": "2024-11-18"},
        catalog,
    ) == ("", "")
    assert _match_slugs(
        {"slug": "qwen3-8-max-0803", "name": "Qwen3.8 Max", "release_date": "2026-08-03"},
        catalog,
    ) == ("", "")
    assert _match_slugs(
        {"slug": "ministral-3-14b", "name": "Ministral 3 14B", "release_date": ""},
        catalog,
    ) == ("", "")


def test_parameter_verified_exact_lookup_never_conflates_sizes():
    catalog = [
        _or("reflection/beam-1.0-501b-a23b", "Reflection: Beam 1.0 501B A23B", "reflection/beam-1.0-501b-a23b-20261016"),
        _or("ibm-granite/granite-4.2-8b", "IBM: Granite 4.2 8B", "ibm-granite/granite-4.2-8b-20260831"),
        _or("google/gemma-4-31b-it", "Google: Gemma 4 31B", "google/gemma-4-31b-it-20260402"),
        _or("qwen/qwen3-coder", "Qwen: Qwen3 Coder 480B A35B", "qwen/qwen3-coder-480b-a35b-07-25"),
    ]
    assert _match_slugs(
        {
            "slug": "reflection-beam",
            "name": "Beam 1.0",
            "parameters_billions": "501",
            "active_parameters_billions": "23",
        },
        catalog,
    ) == ("reflection/beam-1.0-501b-a23b", "")
    assert _match_slugs(
        {"slug": "qwen3-coder-480b-a35b-instruct", "name": "Qwen3 Coder 480B A35B Instruct"},
        catalog,
    ) == ("qwen/qwen3-coder", "")
    # Negative guards: different parameter counts never match
    assert _match_slugs(
        {"slug": "granite-4-2-30b", "name": "Granite 4.2 30B", "parameters_billions": "30"},
        catalog,
    ) == ("", "")
    assert _match_slugs(
        {"slug": "gemma-4-12b", "name": "Gemma 4 12B (Reasoning)", "parameters_billions": "12"},
        catalog,
    ) == ("", "")


def test_exp_match_requires_exact_iso_date_and_plus_stays_distinct():
    catalog = [
        _or(
            "deepseek/deepseek-v4-flash-vision-exp",
            "DeepSeek: DeepSeek V4 Flash Vision Exp",
            "deepseek/deepseek-v4-flash-vision-exp-20260821",
        ),
        _or("cohere/command-a", "Cohere: Command A", "cohere/command-a-03-2025"),
        _or("cohere/command-a-plus", "Cohere: Command A+", "cohere/command-a-plus-05-2026"),
        _or("~openai/gpt-astra-latest", "OpenAI: GPT Astra Latest"),
    ]
    assert _match_slugs(
        {"slug": "deepseek-v4-flash-vision", "name": "DeepSeek V4 Flash Vision (Max)", "release_date": "2026-08-21"},
        catalog,
    ) == ("deepseek/deepseek-v4-flash-vision-exp", "")
    assert _match_slugs(
        {"slug": "deepseek-v4-flash-vision", "name": "DeepSeek V4 Flash Vision (Max)", "release_date": "2026-09-01"},
        catalog,
    ) == ("", "")
    idx = enrich.build_or_index(catalog)
    command_a_hits = [h["id"] for h in enrich.match_aa_to_or({"slug": "command-a", "name": "Command A"}, idx)]
    assert command_a_hits == ["cohere/command-a"]
    assert _match_slugs({"slug": "gpt-astra-latest", "name": "GPT Astra Latest"}, catalog) == ("", "")


def test_negative_guards_pro_tier_and_based_on_derivatives():
    catalog = [
        _or("openai/gpt-6-astra", "OpenAI: GPT-6 Astra", "openai/gpt-6-astra-20260903"),
        _or("openai/gpt-oss-120b", "OpenAI: gpt-oss-120b"),
        _or("z-ai/glm-5.2", "Z.ai: GLM 5.2", "z-ai/glm-5.2-20260616"),
        _or("qwen/qwen3-next-80b-a3b-instruct", "Qwen: Qwen3 Next 80B A3B Instruct"),
    ]
    # Removing '-pro' from SUFFIX_STRIPS prevents silently downgrading a Pro model to base
    assert _match_slugs({"slug": "gpt-6-astra-pro", "name": "GPT-6 Astra Pro"}, catalog) == ("", "")
    # "Based on ..." derivative models never hijack the upstream base model's slug
    assert _match_slugs(
        {"slug": "hypernova-60b", "name": "HyperNova 60B 2605 (High, Based on gpt-oss-120b)"},
        catalog,
    ) == ("", "")
    assert _match_slugs(
        {"slug": "quasar-438b", "name": "Quasar 438B (Max, Based on GLM-5.2)"},
        catalog,
    ) == ("", "")
    assert _match_slugs(
        {"slug": "qwen3-next-80b-a3b-reasoning", "name": "Qwen3 Next 80B A3B (Reasoning)"},
        catalog,
    ) == ("", "")


def test_negative_guards_distinct_variants_and_ambiguous_mmdd_collisions():
    catalog = [
        _or("qwen/qwen3.8-flash", "Qwen: Qwen3.8 Flash", "qwen/qwen3.8-flash-20260826"),
        _or("meta/muse-wonder", "Meta: Muse Wonder", "meta/muse-wonder-20261012"),
        _or("acme/foo", "Acme: Foo", "acme/foo-20250309"),
        _or("acme/foo-v2", "Acme: Foo", "acme/foo-20260309"),
    ]
    # Open-weight 256K Qwen3.8-Flash-Next must NOT conflate with proprietary 1M Qwen3.8 Flash
    assert _match_slugs(
        {"slug": "qwen3-8-flash-next", "name": "Qwen3.8-Flash-Next", "release_date": "2026-08-26"},
        catalog,
    ) == ("", "")
    # Distinct Muse Wonder Full tier must NOT conflate with Muse Wonder
    assert _match_slugs(
        {"slug": "muse-wonder-full", "name": "Muse Wonder Full (Max)", "release_date": "2026-10-12"},
        catalog,
    ) == ("", "")
    # Ambiguous multi-base-ID collisions in exact lookup must return no match rather than guess
    assert _match_slugs(
        {"slug": "foo-0309", "name": "Foo 0309", "release_date": "2026-03-09"},
        catalog,
    ) == ("", "")

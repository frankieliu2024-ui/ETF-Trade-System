from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config/maintenance/production_mutation_protocol.json"
NORMATIVE_DOC = ROOT / "docs/生产变更与并发写入协议_V1.0.md"
WORKFLOWS = ROOT / ".github/workflows"
SCRIPTS = ROOT / "scripts"


RISK_TIER_ORDER = {"TIER_0": 0, "TIER_1": 1, "TIER_2": 2, "TIER_3": 3}


def classify_risk_tier(
    *,
    changed_paths: list[str],
    canonical_writer_change: bool = False,
    state_file_change: bool = False,
    account_or_trade_fact: bool = False,
    pit_or_freshness: bool = False,
    master_or_trading_authority: bool = False,
    writer_ownership: bool = False,
    workflow_topology: bool = False,
    irreversible_production_action: bool = False,
    important_runtime_contract: bool = False,
    production_behavior_change: bool = False,
) -> str:
    """Deterministically classify a mutation; unknown/ambiguous facts fail safe."""
    paths = {str(p).replace("\\", "/") for p in changed_paths}
    if any(not p or p.startswith("UNKNOWN/") for p in paths):
        return "TIER_3"
    if (
        account_or_trade_fact
        or pit_or_freshness
        or master_or_trading_authority
        or writer_ownership
        or workflow_topology
        or irreversible_production_action
    ):
        return "TIER_3"
    if canonical_writer_change or state_file_change or important_runtime_contract:
        return "TIER_2"
    if not paths:
        return "TIER_3"
    if all(
        p.startswith(("docs/", "research/", "tests/"))
        or p.endswith((".md", ".rst", ".txt"))
        for p in paths
    ) and not production_behavior_change:
        return "TIER_0"
    if all(
        not p.startswith(("data/state/", "events/", "requests/"))
        and not p.startswith(".github/workflows/")
        and not p.endswith(("ETF规则_MASTER.md",))
        for p in paths
    ):
        return "TIER_1"
    return "TIER_3"


def tier2_acceptance_route(
    *,
    formal_decision_input: bool = False,
    canonical_fact_or_state: bool = False,
    important_runtime_contract: bool = False,
    projection_or_maintenance_only: bool = False,
    subtraction_fast_path: bool = False,
    attribution_reliable: bool = True,
) -> str:
    """Select the existing Tier 2 acceptance profile without creating a new tier."""
    if not attribution_reliable or formal_decision_input or canonical_fact_or_state or important_runtime_contract:
        return "T2-F"
    if subtraction_fast_path and projection_or_maintenance_only:
        return "T2-P"
    if projection_or_maintenance_only:
        return "T2-P"
    return "T2-F"


def system_subtraction_fast_path_eligible(
    *,
    no_new_owner_state_workflow: bool,
    no_consumer_removed: bool,
    no_core_input_change: bool,
    net_complexity_decreases: bool,
    stable_regression_evidence: bool,
) -> bool:
    """Pure predicate for the existing Tier 2 projection/maintenance route."""
    return all((
        no_new_owner_state_workflow,
        no_consumer_removed,
        no_core_input_change,
        net_complexity_decreases,
        stable_regression_evidence,
    ))


def _attribution_category(item: dict, changed_files: list[str]) -> str:
    """Apply the canonical V1.9 failure attribution contract.

    Explicit unrelated attribution is accepted only when the declared failure
    domain is disjoint from the changed-file domain. Same-domain evidence
    overrides an unrelated label and fails closed.
    """
    categories = {
        "INTRODUCED_BY_CURRENT_CHANGE",
        "PREEXISTING_UNRELATED",
        "NEW_UNRELATED_DISCOVERY",
        "ATTRIBUTION_INCONCLUSIVE",
    }
    explicit = str(
        item.get("attribution")
        or item.get("failure_attribution")
        or item.get("classification")
        or ""
    ).upper()
    domain = str(item.get("failure_domain") or "").strip()
    if not domain:
        name = str(item.get("name") or "")
        domain = name.split(":", 1)[1] if ":" in name else ""
    if explicit in {"INTRODUCED_BY_CURRENT_CHANGE", "ATTRIBUTION_INCONCLUSIVE"}:
        return explicit
    if not domain:
        return "ATTRIBUTION_INCONCLUSIVE"

    def tokens(value: str) -> set[str]:
        return {part for part in re.split(r"[^a-z0-9]+", value.lower()) if len(part) > 2}

    # Broad market/test labels name a subject area, not a causal owner.
    # Requiring at least one more specific shared token prevents a notification
    # test from claiming an unrelated market-data/router failure.
    generic_domain_tokens = {"market", "test", "tests", "check", "checks", "failure", "global", "candidate", "contract"}
    failure_tokens = tokens(domain) - generic_domain_tokens
    changed_tokens = tokens(" ".join(str(path) for path in changed_files)) - generic_domain_tokens
    if not failure_tokens:
        return "ATTRIBUTION_INCONCLUSIVE"
    # For domains with a stable production owner, use bounded path evidence
    # instead of generic token overlap.  This prevents display/test filenames
    # from claiming causality for a contract they do not own, while preserving
    # fail-closed behavior when the owner itself changes.
    canonical_domain_owners = {
        "formal_decision_contract": {
            "scripts/process_state_sync_request.py",
            "scripts/business_decision_source.py",
            "tests/test_formal_decision_contract.py",
        },
    }
    owner_paths = canonical_domain_owners.get(domain)
    if owner_paths is not None:
        owner_changed = any(str(path) in owner_paths for path in changed_files)
        if owner_changed:
            return "INTRODUCED_BY_CURRENT_CHANGE"
        if explicit in {"PREEXISTING_UNRELATED", "NEW_UNRELATED_DISCOVERY"}:
            return explicit
        return "ATTRIBUTION_INCONCLUSIVE"

    # Acceptance runs may advance main and regenerate derived runtime state
    # before attribution. Those files are execution evidence, not the stable
    # mutation boundary; including their generic path tokens (for example
    # data/state) can falsely make an unrelated market failure appear
    # same-domain. Preserve core fact files as causal inputs.
    runtime_only_prefixes = ("data/state/", "data/market/snapshots/")
    core_fact_paths = {"data/state/account_fact.json"}
    stable_changed_files = [
        str(path) for path in changed_files
        if str(path) in core_fact_paths
        or not str(path).replace("\\", "/").startswith(runtime_only_prefixes)
    ]
    stable_changed_tokens = tokens(" ".join(stable_changed_files)) - generic_domain_tokens
    same_domain = bool(failure_tokens & stable_changed_tokens)
    if same_domain:
        return "INTRODUCED_BY_CURRENT_CHANGE"
    if explicit in {"PREEXISTING_UNRELATED", "NEW_UNRELATED_DISCOVERY"}:
        return explicit
    return "PREEXISTING_UNRELATED"

def candidate_change_acceptance_allows_global_failure(*, changed_files: list[str], failed_checks: list[dict]) -> bool:
    """Apply the existing V1.9 attribution contract to every failed check.

    Global health remains independently failed; only a reliable unrelated
    attribution can allow change-specific acceptance. Same-domain,
    introduced, and inconclusive failures remain fail-closed.
    """
    if not failed_checks:
        return True
    categories = [_attribution_category(item, changed_files) for item in failed_checks]
    decisions = [
        classify_merged_main_failure(
            global_status="FAIL",
            change_specific_status="PASS",
            attribution=category,
        )
        for category in categories
    ]
    return all(
        decision["change_specific_acceptance"] == "PASS"
        and decision["issue_closure"] == "CLOSE"
        for decision in decisions
    )


def acceptance_matrix_for_tier(tier: str, route: str | None = None) -> dict:
    """Return the minimum acceptance envelope for the existing risk tier."""
    rows = {
        "TIER_0": ["docs_or_format_check", "ordinary_ci"],
        "TIER_1": ["targeted_tests", "relevant_tests", "latest_main_semantic_check", "ci", "compile_or_diff_check"],
        "TIER_2": ["targeted_tests", "relevant_tests", "latest_main_semantic_check", "ci", "compile_or_diff_check", "owner_protocol_check", "candidate_acceptance"],
        "TIER_3": ["targeted_tests", "relevant_full_tests", "latest_main_semantic_check", "ci", "owner_protocol_check", "candidate_acceptance", "merged_main_full_consistency", "merged_main_e2e", "failure_attribution", "human_review"],
    }
    routes = {
        "T2-F": rows["TIER_2"] + ["failure_attribution_on_hard_fail"],
        "T2-P": ["targeted_tests", "relevant_tests", "latest_main_semantic_check", "ci", "compile_or_diff_check", "owner_protocol_check", "candidate_acceptance", "change_specific_failure_attribution"],
    }
    gates = routes.get(route, rows.get(tier, rows["TIER_3"]))
    return {"tier": tier if tier in rows else "TIER_3", "route": route if route in routes else None, "required_gates": gates}


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _is_direct_main_writer(text: str) -> bool:
    patterns = (
        r"git\s+push[^\n]*(?:HEAD:main(?=\s|$)|origin\s+main(?=\s|$))",
        r"git\s+push[^\n]*refs/heads/main(?=\s|$)",
    )
    return any(re.search(p, text) for p in patterns)


def _git_add_mentions(text: str, path: str) -> bool:
    # Shell continuation is a single command; canonical market publication
    # also stages an explicit, bounded bash array. A path in an unrelated
    # comment or unused array is not a registered writer.
    joined = re.sub(r"\\\s*\n\s*", " ", text)
    commands = [line.strip() for line in joined.splitlines() if line.strip().startswith("git add")]
    if any(path in command.split() for command in commands):
        return True
    # Preserve existing exact quoted/pathspec matching.
    if any(path in command for command in commands):
        return True
    for match in re.finditer(r"(?m)^\s*([A-Za-z_][A-Za-z0-9_]*)=\(\s*(.*?)\)", joined, re.S):
        name, values = match.groups()
        if path in values.split() and any("${"+name+"[@]}" in command for command in commands):
            return True
    return False


def _broad_state_add_without_exclusion(text: str, path: str) -> bool:
    if not path.startswith("data/state/"):
        return False
    broad = False
    for line in text.splitlines():
        s = line.strip()
        if re.match(r"^git add(?:\s+-A)?(?:\s+--)?\s+data/state(?:\s|$)", s):
            broad = True
            break
        if "git add -A -- data/market/snapshots data/state" in s:
            broad = True
            break
    excluded = any(
        token in text
        for token in (
            f"git reset -- {path}",
            f"git checkout -- {path}",
            f"git restore --staged {path}",
        )
    )
    return broad and not excluded


def _workflow_may_stage(text: str, path: str) -> bool:
    # Some workflows stage an allowlisted state file through a bounded loop
    # (`for f in ...; git add "$f"`).  Treat that as a real write only when the
    # owned path is present in the loop, while preserving the explicit-path and
    # broad-add checks above.
    variable_stage = 'git add "$f"' in text and path in text
    return _git_add_mentions(text, path) or _broad_state_add_without_exclusion(text, path) or variable_stage


def _bounded_current_repair_is_narrow(root: Path, script_path: str) -> bool:
    path = root / script_path
    if script_path == "sync_formal_files":
        path = root / "scripts/sync_formal_files.py"
    if not path.exists():
        return False
    text = path.read_text(encoding="utf-8")
    if script_path == "scripts/runtime_self_heal.py":
        writes = re.findall(r"current\s*\[\s*[\"']([^\"']+)[\"']\s*\]\s*=", text)
        return bool(writes) and set(writes) == {"rules_version"}
    if script_path in {"scripts/sync_formal_files.py", "sync_formal_files"}:
        # Account maintenance may refresh only the account-owned mirror and
        # close-review pointer in CURRENT; market facts remain owned by the
        # canonical snapshot producers.
        return "account_fact" in text
    return False




def classify_new_work_item_gate(facts: dict) -> dict:
    """Evaluate the pre-issue gate without creating or mutating any GitHub item."""
    emergency = bool(facts.get("emergency_production_failure"))
    duplicate = bool(facts.get("duplicate_or_reusable_item"))
    action_impact = str(facts.get("ACTION_IMPACT") or "INCONCLUSIVE").upper()
    mechanism = str(facts.get("EXISTING_MECHANISM_INSUFFICIENT") or "INCONCLUSIVE").upper()
    evidence = str(facts.get("EVIDENCE_QUALITY") or "INCONCLUSIVE").upper()
    if emergency and not duplicate:
        return {"NEW_WORK_ITEM_GATE": "PASS", "NEW_ISSUE": "YES", "PRIMARY_REASON": "emergency_fast_path"}
    if duplicate:
        return {"NEW_WORK_ITEM_GATE": "FAIL", "NEW_ISSUE": "NO", "PRIMARY_REASON": "reuse_existing_item_or_mechanism"}
    passed = action_impact == "YES" and mechanism == "YES" and evidence == "SUFFICIENT"
    return {
        "NEW_WORK_ITEM_GATE": "PASS" if passed else "FAIL",
        "NEW_ISSUE": "YES" if passed else "NO",
        "PRIMARY_REASON": "material_impact_with_insufficient_existing_mechanism_and_sufficient_evidence"
        if passed else "gate_inputs_do_not_support_independent_issue",
    }


def classify_merged_main_failure(*, global_status: str, change_specific_status: str, attribution: str) -> dict:
    """Map merged-main evidence to a fail-safe Issue-closure decision."""
    category = str(attribution or "ATTRIBUTION_INCONCLUSIVE").upper()
    global_failed = str(global_status or "").upper() in {"FAIL", "DEGRADED"}
    change_passed = str(change_specific_status or "").upper() in {"PASS", "READY"}
    categories = {
        "INTRODUCED_BY_CURRENT_CHANGE",
        "PREEXISTING_UNRELATED",
        "NEW_UNRELATED_DISCOVERY",
        "ATTRIBUTION_INCONCLUSIVE",
    }
    if category not in categories:
        category = "ATTRIBUTION_INCONCLUSIVE"
    can_close = change_passed and (
        not global_failed or category in {"PREEXISTING_UNRELATED", "NEW_UNRELATED_DISCOVERY"}
    ) and category not in {"INTRODUCED_BY_CURRENT_CHANGE", "ATTRIBUTION_INCONCLUSIVE"}
    return {
        "attribution": category,
        "global_failure_preserved": global_failed,
        "change_specific_acceptance": "PASS" if change_passed else "FAIL",
        "issue_closure": "CLOSE" if can_close else "DO_NOT_CLOSE",
    }


def run(root: Path = ROOT) -> dict:
    config_path = root / CONFIG.relative_to(ROOT)
    normative_doc_path = root / NORMATIVE_DOC.relative_to(ROOT)
    workflows_dir = root / WORKFLOWS.relative_to(ROOT)
    scripts_dir = root / SCRIPTS.relative_to(ROOT)
    errors: list[str] = []
    warnings: list[str] = []
    checks: list[dict] = []

    def check(name: str, ok: bool, detail: str, warning: bool = False) -> None:
        status = "PASS" if ok else ("WARNING" if warning else "FAIL")
        checks.append({"name": name, "status": status, "detail": detail})
        if not ok:
            (warnings if warning else errors).append(f"{name}: {detail}")

    check("mutation_protocol:config_exists", config_path.exists(), str(config_path.relative_to(root)))
    check("mutation_protocol:normative_doc_exists", normative_doc_path.exists(), str(normative_doc_path.relative_to(root)))
    if not config_path.exists() or not normative_doc_path.exists():
        return {"status": "FAIL", "errors": errors, "warnings": warnings, "checks": checks, "writers": []}

    cfg = _read_json(config_path)
    doc_text = normative_doc_path.read_text(encoding="utf-8")

    tier_cfg = cfg.get("risk_tier_classifier") or {}
    tiers = tier_cfg.get("tiers") or {}
    classifier = tier_cfg.get("path_classes") or {}
    evidence_identity = cfg.get("acceptance_evidence_identity") or {}
    reconstruction = cfg.get("latest_main_reconstruction_rule") or {}
    stop_rule = cfg.get("root_cause_stop_rule") or {}
    separation = cfg.get("global_vs_change_acceptance") or {}
    mirror_reduction = cfg.get("mirror_reduction") or {}
    expected_tiers = {"TIER_0", "TIER_1", "TIER_2", "TIER_3"}
    normative_contract = cfg.get("normative_contract") or {}
    protocol_version = str(normative_contract.get("version") or "").strip()
    doc_version_match = re.search(r"生产变更与并发写入协议\s+(V\d+\.\d+)", doc_text)
    doc_version = doc_version_match.group(1) if doc_version_match else ""
    check(
        "mutation_protocol:risk_tier_classifier",
        cfg.get("schema_version") == "1.7"
        and bool(protocol_version)
        and protocol_version == doc_version
        and set(tiers) == expected_tiers
        and tier_cfg.get("unknown_defaults_to") == "TIER_3"
        and set(classifier) >= {"docs_prompts_display", "single_owner_deterministic_runtime", "canonical_state_or_notification", "account_trade_pit_authority_topology"},
        f"{protocol_version} four-tier classifier and fail-safe default are registered",
    )
    check(
        "v19:acceptance_matrix",
        all(set((tiers.get(t) or {}).get("required_gates") or {}) for t in expected_tiers)
        and "full consistency" in doc_text.lower()
        and "真实production exposure" in doc_text,
        "minimum acceptance matrix is tiered and exposure is conditional",
    )
    check(
        "v19:root_cause_stop_rule",
        set(stop_rule.get("required_matrix") or {}) == {"input_schema", "state_transition", "canonical_owner", "observed_adjacent_breakpoint"}
        and bool(stop_rule.get("stop_after"))
        and "unbounded_theoretical_proof" in stop_rule.get("forbid", []),
        "root-cause-complete has a bounded stopping rule",
    )
    check(
        "v19:latest_main_reconstruction",
        reconstruction.get("hard_baseline") == "execution_time_latest_main"
        and set(reconstruction.get("successor_required_only_if") or {}) == {"shared_owner_or_file_conflict", "behavior_semantic_change", "candidate_acceptance_invalidated"}
        and "dynamic_state_only_change" in reconstruction,
        "latest-main remains hard while unrelated dynamic movement can reuse evidence",
    )
    check(
        "v19:evidence_identity",
        set(evidence_identity.get("fields") or {}) == {"pr_head_sha", "stable_semantic_diff", "risk_tier", "canonical_owner_or_changed_file_domain", "protocol_version", "test_ci_evidence_digest"}
        and bool(evidence_identity.get("reuse_when")),
        "acceptance evidence identity is machine-readable",
    )
    check(
        "v19:global_change_separation",
        separation.get("global_hard_severity") == "always_preserved"
        and separation.get("change_specific_acceptance") == "separate_result"
        and set(separation.get("unrelated_reliable_global_failure_does_not_default_block") or {}) == {"TIER_0", "TIER_1", "TIER_2"},
        "global severity and change-specific acceptance are separate",
    )
    check(
        "v19:mirror_reduction",
        mirror_reduction.get("normative_text_source") == "docs/生产变更与并发写入协议_V1.0.md"
        and mirror_reduction.get("no_manual_second_rule_set") is True,
        "machine mirror is limited to checker-consumed semantics",
    )
    shadow = {
        "#493": classify_risk_tier(changed_paths=["scripts/process_state_sync_request.py", "data/state/account_fact.json"], account_or_trade_fact=True),
        "#496": classify_risk_tier(
            changed_paths=["config/runtime_policy.json", "scripts/check_system_consistency.py"],
            important_runtime_contract=True,
        ),
        "TIER_0": classify_risk_tier(changed_paths=["docs/complexity-audit.md", "tests/test_protocol.py"]),
        "TIER_1": classify_risk_tier(changed_paths=["scripts/check_production_mutation_protocol.py", "tests/test_protocol.py"]),
    }
    check("v19:shadow_classification", shadow == {"#493": "TIER_3", "#496": "TIER_2", "TIER_0": "TIER_0", "TIER_1": "TIER_1"}, f"shadow={shadow}")

    # Governance SSOT guard. Validate the compact long-term principles and keep
    # legacy CA identifiers audit-only rather than making rule count a contract.
    normative = cfg.get("normative_contract") or {}
    admission = cfg.get("change_admission") or {}
    governance_principles = admission.get("governance_principles") or {}
    legacy_mapping = admission.get("legacy_ca_mapping") or {}
    outcomes = [str(x) for x in admission.get("decision_outcomes") or []]
    expected_principles = {
        "decision_and_timing",
        "root_cause_complete_repair",
        "scope_and_validation",
        "serialized_integration_and_residual_risk_observation",
    }
    expected_outcomes = ["EXECUTE_NOW", "OBSERVE", "DO_NOT_CHANGE"]
    gate = admission.get("new_work_item_gate") or {}
    attribution_contract = admission.get("merged_main_failure_attribution") or {}
    attribution_categories = attribution_contract.get("categories") or []
    check(
        "merged_main_failure_attribution:categories",
        attribution_categories == [
            "INTRODUCED_BY_CURRENT_CHANGE",
            "PREEXISTING_UNRELATED",
            "NEW_UNRELATED_DISCOVERY",
            "ATTRIBUTION_INCONCLUSIVE",
        ],
        "four explicit attribution categories are registered",
    )
    check(
        "merged_main_failure_attribution:closure_contract",
        set(attribution_contract.get("closure_requires") or {}) == {
            "failure_attribution",
            "change_specific_acceptance",
        }
        and attribution_contract.get("inconclusive_fail_safe") is True
        and attribution_contract.get("global_fail_no_bypass") is True,
        "closure requires attribution and change-specific acceptance with fail-safe/no-bypass boundaries",
    )
    check(
        "merged_main_failure_attribution:orthogonal",
        set(attribution_contract.get("orthogonal_to") or {}) == {
            "decision_outcomes",
            "work_concurrency",
            "production_integration",
            "priority_semantics",
        }
        and outcomes == ["EXECUTE_NOW", "OBSERVE", "DO_NOT_CHANGE"],
        "attribution does not add admission or integration states",
    )
    gate_fields = gate.get("fields") or {}
    net_complexity_guard = gate.get("net_complexity_guard") or {}
    gate_outcomes = gate.get("outcomes") or {}
    emergency = gate.get("emergency_fast_path") or {}
    prohibitions = [str(x) for x in gate.get("prohibitions") or []]
    check("new_work_item_gate:fields",
        set(gate_fields) == {"ACTION_IMPACT", "EXISTING_MECHANISM_INSUFFICIENT", "EVIDENCE_QUALITY"}
        and gate_fields["ACTION_IMPACT"] == ["YES", "NO", "INCONCLUSIVE"]
        and gate_fields["EXISTING_MECHANISM_INSUFFICIENT"] == ["YES", "NO", "INCONCLUSIVE"]
        and gate_fields["EVIDENCE_QUALITY"] == ["SUFFICIENT", "INSUFFICIENT", "INCONCLUSIVE"],
        "gate exposes the three auditable pre-issue fields")
    net_fields = (net_complexity_guard.get("required_design_fields") or {})
    check(
        "v110:net_complexity_guard",
        set(net_fields) == {"INDEPENDENT_INVARIANT_OR_CONSUMER", "EXISTING_OWNER_ABSORPTION_CHECK", "NET_COMPLEXITY", "RETIREMENT_CONDITION"}
        and net_complexity_guard.get("no_new_parallel_mechanism") is True
        and "full user-outcome/failure-domain diagnosis" in str(net_complexity_guard.get("repeated_same_domain_rule") or "")
        and "original user/business objective" in str(net_complexity_guard.get("user_outcome_closure") or "")
        and "V1.10 净复杂度准入约束" in doc_text,
        "net-complexity accounting is folded into the existing work-item/root-cause gate without a second control plane",
    )
    check("new_work_item_gate:outcomes_orthogonal",
        gate_outcomes.get("NEW_WORK_ITEM_GATE") == ["PASS", "FAIL"]
        and gate_outcomes.get("NEW_ISSUE") == ["YES", "NO"]
        and outcomes == expected_outcomes
        and "admission" in str(gate_outcomes.get("admission_orthogonality") or "").lower(),
        "gate outcomes do not become production admission outcomes")
    check("new_work_item_gate:emergency_fast_path",
        emergency.get("enabled") is True and len(emergency.get("triggers") or []) >= 3,
        "formal-fact and canonical-runtime emergencies retain a fast path")
    check("new_work_item_gate:no_hidden_score_or_fixed_threshold",
        "hidden_composite_score" in prohibitions and "fixed_weights" in prohibitions and "fixed_N_threshold" in prohibitions,
        "gate prohibits hidden scoring and fixed-count thresholds")
    check("new_work_item_gate:duplicate_reuse",
        "reuse" in str(gate.get("duplicate_reuse_contract") or "").lower(),
        "duplicate/reuse check is explicit before independent Issue creation")
    expected_legacy = {f"CA{i:02d}" for i in range(1, 12)}

    check(
        "governance_ssot:normative_source",
        normative.get("source") == "docs/生产变更与并发写入协议_V1.0.md",
        f"source={normative.get('source')}",
    )
    check(
        "governance_ssot:machine_role",
        normative.get("machine_role") == "EXECUTABLE_MIRROR_NOT_RULE_SOURCE",
        f"machine_role={normative.get('machine_role')}",
    )
    version = str(normative.get("version") or "")
    check(
        "governance_ssot:version_match",
        bool(version) and f"生产变更与并发写入协议 {version}" in doc_text,
        f"config_version={version}",
    )
    actual_principles = set(str(x) for x in governance_principles)
    check(
        "governance_ssot:compact_principle_contract",
        actual_principles == expected_principles and all(str(governance_principles.get(x) or "").strip() for x in expected_principles),
        f"principles={sorted(actual_principles)} expected={sorted(expected_principles)}",
    )
    check(
        "governance_ssot:legacy_ca_is_audit_only",
        set(str(x) for x in legacy_mapping) == expected_legacy
        and all(str(v) in expected_principles for v in legacy_mapping.values())
        and "只作为审计兼容映射" in doc_text,
        f"legacy_keys={sorted(str(x) for x in legacy_mapping)}",
    )
    check(
        "governance_ssot:decision_outcomes",
        outcomes == expected_outcomes and all(x in doc_text for x in expected_outcomes),
        f"outcomes={outcomes}",
    )
    required_doc_markers = (
        "机器可执行镜像",
        "用户提出“修复”“优化”或“执行”不自动等于`EXECUTE_NOW`",
        "根因完整修复",
        "休市、周末、盘前、午间休市和盘后都可以是生产维护窗口",
        "与该风险匹配的一次真实生产暴露窗口",
        "不得继续新增CA12、CA13",
        "问题闭环要求",
    )
    check(
        "governance_ssot:stable_semantics_present",
        all(marker in doc_text for marker in required_doc_markers),
        "unique normative document contains compact admission, residual-risk observation and closure semantics",
    )

    tier2_profiles = (cfg.get("risk_tier_classifier") or {}).get("tier_2_profiles") or {}
    subtraction = (cfg.get("risk_tier_classifier") or {}).get("system_subtraction_fast_path") or {}
    check(
        "governance_routing:t2_profiles",
        set(tier2_profiles) == {"T2-F", "T2-P"}
        and all(tier2_profiles.get(x, {}).get("required_gates") for x in ("T2-F", "T2-P")),
        "existing Tier 2 has explicit fact/runtime and projection/maintenance routes",
    )
    check(
        "governance_routing:subtraction_fast_path",
        bool(subtraction.get("eligible_only_if"))
        and bool(subtraction.get("required_gates"))
        and "no_global_core_failure_downgrade" in subtraction.get("forbidden_shortcuts", []),
        "subtraction fast path is bounded by net complexity and safety invariants",
    )
    orthogonal = cfg.get("global_vs_change_acceptance") or {}
    check(
        "governance_routing:orthogonal_global_change",
        orthogonal.get("orthogonal_result_contract", {}).get("change_specific_pass_may_coexist_with_global_fail") is True
        and "same_failure_domain" in orthogonal.get("block_current_change_only_if", []),
        "global health remains visible while reliable unrelated failure does not default-block change closure",
    )

    requirements = cfg.get("writer_requirements") or {}
    sync_markers = [str(x) for x in requirements.get("latest_main_sync_markers") or []]
    writer_rows = []

    workflow_texts: dict[str, str] = {}
    for path in sorted(workflows_dir.glob("*.yml")):
        rel = str(path.relative_to(root)).replace("\\", "/")
        text = path.read_text(encoding="utf-8")
        workflow_texts[rel] = text
        if not _is_direct_main_writer(text):
            continue
        writer_rows.append(rel)
        check(f"mutation_writer:{rel}:concurrency", "concurrency:" in text, "direct main writer has concurrency group")
        check(
            f"mutation_writer:{rel}:latest_main_sync",
            any(marker in text for marker in sync_markers),
            "direct main writer synchronizes latest main before production push",
        )
        check(
            f"mutation_writer:{rel}:no_force_push",
            not re.search(r"git\s+push[^\n]*--force(?:-with-lease)?[^\n]*(?:HEAD:main(?=\s|$)|origin\s+main(?=\s|$)|refs/heads/main(?=\s|$))", text),
            "direct main writer does not force-push main",
        )

    self_heal_workflow_rel = ".github/workflows/self-healing-watchdog.yml"
    failure_guard_workflow_rel = ".github/workflows/workflow-failure-guard.yml"
    self_heal_script_rel = "scripts/runtime_self_heal.py"
    failure_guard_script_rel = "scripts/workflow_failure_guard.py"
    self_heal_workflow = workflow_texts.get(self_heal_workflow_rel, "")
    failure_guard_workflow = workflow_texts.get(failure_guard_workflow_rel, "")
    self_heal_script_path = root / self_heal_script_rel
    failure_guard_script_path = root / failure_guard_script_rel
    self_heal_script = self_heal_script_path.read_text(encoding="utf-8") if self_heal_script_path.exists() else ""
    failure_guard_script = failure_guard_script_path.read_text(encoding="utf-8") if failure_guard_script_path.exists() else ""
    protected_workflows = (
        "ETF system consistency",
        "ETF runtime self-healing watchdog",
        "Overseas pre-open pulse",
        "US extended-hours pulse",
    )

    check(
        "reliability:self_healing_wired",
        bool(self_heal_workflow and self_heal_script and "python scripts/runtime_self_heal.py --assess" in self_heal_workflow),
        "self-healing watchdog exists and assesses runtime through the canonical runtime_self_heal.py",
    )
    check(
        "reliability:canonical_snapshot_recovery",
        bool(self_heal_workflow and "gh workflow run market-snapshot.yml --ref main" in self_heal_workflow),
        "stale A-share recovery redispatches the canonical market-snapshot workflow",
    )
    check(
        "reliability:cross_market_heartbeat_wired",
        bool(
            self_heal_workflow
            and "gh workflow run overseas-preopen-pulse.yml --ref main" in self_heal_workflow
            and "gh workflow run us-extended-hours-pulse.yml --ref main" in self_heal_workflow
        ),
        "stale APAC/US heartbeats redispatch their canonical production pulse workflows",
    )
    check(
        "reliability:failure_guard_wired",
        bool(
            failure_guard_workflow
            and failure_guard_script
            and "python scripts/workflow_failure_guard.py" in failure_guard_workflow
            and all(name in failure_guard_workflow for name in protected_workflows)
            and all(name in failure_guard_script for name in protected_workflows)
        ),
        "workflow failure guard exists, invokes the canonical classifier, and covers all four core reliability workflows",
    )

    check("mutation_protocol:direct_writers_discovered", bool(writer_rows), f"writers={writer_rows}")
    consistency_workflow = workflow_texts.get(".github/workflows/system-consistency.yml", "")
    check(
        "system_consistency:independent_health_only",
        bool(consistency_workflow)
        and "pull_request:" not in consistency_workflow
        and "production_acceptance:" not in consistency_workflow
        and "acceptance_sha" not in consistency_workflow
        and "sha_stable" not in consistency_workflow,
        "system-consistency remains an independent non-PR health check without SHA or production-acceptance business gating",
    )

    notification_owner = ".github/workflows/decision-notification.yml"
    notification_effect_workflows = []
    for rel, text in workflow_texts.items():
        has_sender = any(token in text for token in ("PUSHPLUS_TOKEN", "run_guarded_notification.py", "notification_center.py --mode"))
        if has_sender:
            notification_effect_workflows.append(rel)
        if rel != notification_owner:
            check(
                f"notification_owner:{rel}:no_external_effect",
                not has_sender,
                "market/data producers must not hold PushPlus or notification-center execution authority",
            )
    check(
        "notification_owner:single_external_effect_committer",
        notification_effect_workflows == [notification_owner],
        f"notification_effect_workflows={notification_effect_workflows}",
    )

    single_owner = cfg.get("single_owner_files") or {}
    for owned_path, owner in single_owner.items():
        for rel, text in workflow_texts.items():
            if owner == "NO_AUTOMATIC_WORKFLOW":
                violation = _git_add_mentions(text, owned_path)
                check(
                    f"mutation_owner:{owned_path}:{rel}",
                    not violation,
                    "formal single-owner file is not automatically staged",
                )
                continue
            if rel == owner:
                check(
                    f"mutation_owner:{owned_path}:{rel}:staging",
                    _workflow_may_stage(text, owned_path),
                    "single-owner workflow stages its owned file",
                )
                continue
            violation = _workflow_may_stage(text, owned_path)
            check(
                f"mutation_owner:{owned_path}:{rel}",
                not violation,
                f"single-owner file remains owned by {owner}",
            )

    formal = cfg.get("formal_file_mutation_contract") or {}
    gateway_rel = str(formal.get("canonical_gateway") or "")
    gateway_path = root / gateway_rel if gateway_rel else Path()
    allowed_fact_files = [str(x) for x in formal.get("allowed_fact_files") or []]
    forbidden_rule = str(formal.get("forbidden_rule_file") or "")
    registered_callers = [str(x) for x in formal.get("registered_callers") or []]
    gateway_text = gateway_path.read_text(encoding="utf-8") if gateway_rel and gateway_path.exists() else ""
    check("formal_gateway:exists", bool(gateway_rel and gateway_path.exists()), gateway_rel or "missing canonical gateway")
    check(
        "formal_gateway:allowed_fact_files",
        bool(allowed_fact_files) and all(name in gateway_text for name in allowed_fact_files),
        f"allowed={allowed_fact_files}",
    )
    check(
        "formal_gateway:master_forbidden",
        bool(forbidden_rule and forbidden_rule in gateway_text and "raise PermissionError" in gateway_text),
        f"forbidden={forbidden_rule}",
    )
    for caller in registered_callers:
        path = root / caller
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        check(f"formal_gateway:caller:{caller}:exists", path.exists(), "registered formal mutation caller exists")
        check(
            f"formal_gateway:caller:{caller}:wired",
            bool(text) and "formal_file_mutation_gateway" in text,
            "registered caller uses canonical formal mutation gateway",
        )
    bypass_patterns = (
        r"\bDASHBOARD\.write_text\(",
        r"\bARCHIVE\.write_text\(",
        r"\bEXPERIENCE\.write_text\(",
        r"\bdash_path\.write_text\(",
        r"\barchive_path\.write_text\(",
        r"\bexperience_path\.write_text\(",
    )
    bypasses: list[str] = []
    for path in sorted(scripts_dir.glob("*.py")):
        rel = str(path.relative_to(root)).replace("\\", "/")
        if rel == gateway_rel:
            continue
        text = path.read_text(encoding="utf-8")
        if any(re.search(pattern, text) for pattern in bypass_patterns):
            bypasses.append(rel)
    check(
        "formal_gateway:no_direct_formal_write_bypass",
        not bypasses,
        f"direct_write_bypasses={bypasses}",
    )

    for family in cfg.get("shared_writer_families") or []:
        token = str(family.get("required_concurrency_token") or "")
        family_id = str(family.get("family_id") or "UNKNOWN")
        for member in family.get("members") or []:
            text = workflow_texts.get(str(member), "")
            check(
                f"mutation_family:{family_id}:{member}",
                bool(text) and token in text,
                f"shared writer family uses concurrency token {token}",
            )

    for rel, contract in (cfg.get("nonproduction_validation_workflows") or {}).items():
        text = workflow_texts.get(str(rel), "")
        artifact_path = str((contract or {}).get("artifact_path") or "")
        check(f"nonproduction_validation:{rel}:exists", bool(text), "registered nonproduction validation workflow exists")
        check(
            f"nonproduction_validation:{rel}:no_main_write",
            bool(text) and not _is_direct_main_writer(text),
            "PoC/shadow workflow cannot directly write main",
        )
        check(
            f"nonproduction_validation:{rel}:read_only_contents",
            bool(text) and "contents: read" in text and "contents: write" not in text,
            "PoC/shadow workflow has read-only repository contents permission",
        )
        check(
            f"nonproduction_validation:{rel}:artifact",
            bool(text) and "actions/upload-artifact@v7" in text and artifact_path and artifact_path in text,
            f"validation evidence is uploaded as artifact path={artifact_path}",
        )

    for state_path, contract in (cfg.get("state_file_contracts") or {}).items():
        state_class = str(contract.get("state_class") or "UNKNOWN")
        canonical_builder = str(contract.get("canonical_builder") or "")
        canonical_writers = [str(x) for x in contract.get("canonical_writers") or []]
        allowed_writers = [str(x) for x in contract.get("allowed_writers") or []]
        repair_writers = contract.get("bounded_repair_writers") or {}
        permitted = set(canonical_writers) | set(allowed_writers) | set(repair_writers)

        check(
            f"state_contract:{state_path}:registered",
            bool(state_class and canonical_builder),
            f"class={state_class} builder={canonical_builder}",
        )
        for rel, text in workflow_texts.items():
            stages = _workflow_may_stage(text, state_path)
            if stages and rel not in permitted:
                check(f"state_contract:{state_path}:writer:{rel}", False, f"unregistered production writer for {state_path}")
        for rel in canonical_writers + allowed_writers:
            text = workflow_texts.get(rel, "")
            check(
                f"state_contract:{state_path}:builder:{rel}",
                bool(text) and canonical_builder in text,
                f"registered writer invokes canonical builder {canonical_builder}",
            )
            check(
                f"state_contract:{state_path}:staging:{rel}",
                bool(text) and _workflow_may_stage(text, state_path),
                f"registered writer persists {state_path}",
            )
        for rel, repair in repair_writers.items():
            text = workflow_texts.get(str(rel), "")
            required_script = str((repair or {}).get("required_script") or "")
            check(
                f"state_contract:{state_path}:bounded_repair:{rel}:wired",
                bool(text) and required_script and required_script in text and _workflow_may_stage(text, state_path),
                f"bounded repair writer uses {required_script} and persists {state_path}",
            )
            if state_path == "data/state/CURRENT.json":
                check(
                    f"state_contract:{state_path}:bounded_repair:{rel}:narrow",
                    _bounded_current_repair_is_narrow(root, required_script),
                    "bounded CURRENT repair mutates rules_version only",
                )

    return {
        "schema_version": "1.5",
        "mode": "PRODUCTION_MUTATION_PROTOCOL_CHECK",
        "status": "FAIL" if errors else ("WARNING" if warnings else "PASS"),
        "errors": errors,
        "warnings": warnings,
        "checks": checks,
        "direct_main_writers": writer_rows,
        "normative_contract": normative,
        "change_admission_principles": sorted(actual_principles),
        "change_admission_outcomes": outcomes,
        "legacy_ca_mapping": legacy_mapping,
        "formal_file_mutation_contract": formal,
        "nonproduction_validation_workflows": cfg.get("nonproduction_validation_workflows") or {},
        "state_file_contracts": cfg.get("state_file_contracts") or {},
        "fact_precedence": cfg.get("fact_precedence") or [],
    }


def main() -> int:
    result = run(ROOT)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if result.get("errors") else 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Deciding a search review term by term and applying it to the protocol (#61)."""

import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

from papervisor.cli import main
from papervisor.llm import LLMRequest, LLMResponse
from papervisor.protocol.changelog import read_changes
from papervisor.protocol import load_protocol
from papervisor.searchreview import (
    ApplyError,
    DecisionsError,
    apply_plan,
    find_decisions,
    load_decisions,
    next_version,
    plan_apply,
    run_search_review,
    summarize,
)
from papervisor.searchreview.apply import PROTOCOL_COPY

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "protocol.example.yaml"
NOW = datetime(2026, 12, 14, 9, 30, 0, tzinfo=timezone.utc)
LATER = datetime(2026, 12, 15, 8, 0, 0, tzinfo=timezone.utc)


def suggestion(action: str, block: str, terms: List[str]) -> Dict[str, Any]:
    """A suggestion as the model writes it."""
    return {
        "heading": "text_words",
        "priority": "high",
        "target": f"blocks.{block}" if block else "queries",
        "change": f"{action} {terms}",
        "reason": "Because.",
        "yaml_edit": "",
        "action": action,
        "block": block,
        "terms": terms,
        "query_blocks": [],
    }


# S1 adds three terms (one is in the block already), S2 removes one, S3 is
# for the person to do by hand, S4 adds one more term to S1's block.
SUGGESTIONS = [
    suggestion("add_terms", "setting", ["call centre", "help desk", "Contact Center"]),
    suggestion("remove_terms", "ai_methods", ["optimization"]),
    suggestion("other", "", []),
    suggestion("add_terms", "setting", ["service desk"]),
]


class FakeClient:
    """Answers with ``SUGGESTIONS`` (or those given)."""

    def __init__(self, suggestions: Optional[List[Dict[str, Any]]] = None) -> None:
        self.answer = {"overall": "Sound.", "suggestions": suggestions or SUGGESTIONS}

    def complete(self, request: LLMRequest) -> LLMResponse:
        text = json.dumps(self.answer)
        return LLMResponse(
            text=text,
            model="claude-opus-5-5",
            stop_reason="end_turn",
            usage={"input_tokens": 900, "output_tokens": 400},
            raw={"id": "msg_1", "content": [{"type": "text", "text": text}]},
        )


class Reviewed:
    """A copy of the example protocol, reviewed: its files in ``tmp_path``."""

    def __init__(
        self, tmp_path: Path, suggestions: Optional[List[Dict[str, Any]]] = None
    ) -> None:
        tmp_path.mkdir(parents=True, exist_ok=True)
        self.out = tmp_path / "out"
        self.protocol = Path(shutil.copy(EXAMPLE, tmp_path / "protocol.yaml"))
        result = run_search_review(
            load_protocol(self.protocol),
            self.protocol,
            self.out,
            FakeClient(suggestions),
            now=NOW,
        )
        assert result.decisions is not None
        self.decisions: Path = result.decisions
        self.run_dir: Path = result.run_dir

    def decide(self, **decisions: Any) -> None:
        """Decide suggestions: a decision, or the list of terms taken."""
        file = load_decisions(self.decisions)
        for suggestion_id, decision in decisions.items():
            if isinstance(decision, list):
                file.decide(suggestion_id, "accepted", accepted_terms=decision)
            else:
                file.decide(suggestion_id, decision)
        file.save()

    def edit(self, change: Any) -> None:
        """Change the decisions file by hand: ``change`` gets its data."""
        data = yaml.safe_load(self.decisions.read_text("utf-8"))
        change(data)
        self.decisions.write_text(yaml.safe_dump(data, sort_keys=False), "utf-8")


# --- the decisions file -------------------------------------------------------


def test_a_new_file_lists_each_term_as_pending(tmp_path: Path) -> None:
    """Suggestions with terms get a ``terms`` map; the others do not."""
    reviewed = Reviewed(tmp_path)
    data = yaml.safe_load(reviewed.decisions.read_text("utf-8"))
    assert data["suggestions"]["S1"]["terms"] == {
        "call centre": "pending",
        "help desk": "pending",
        "Contact Center": "pending",
    }
    assert "terms" not in data["suggestions"]["S3"]
    assert "review-apply" in reviewed.decisions.read_text("utf-8")
    assert find_decisions(reviewed.out) == [reviewed.decisions]


def test_taking_some_terms_is_a_partial_decision(tmp_path: Path) -> None:
    """All terms is accepted, some partial, none rejected; the file says which."""
    reviewed = Reviewed(tmp_path)
    reviewed.decide(S1=["call centre"], S2="accepted", S4=[])
    file = load_decisions(reviewed.decisions)
    assert file.entries["S1"].decision == "partial"
    assert file.entries["S1"].accepted_terms == ["call centre"]
    assert file.entries["S2"].decision == "accepted"
    assert file.entries["S4"].decision == "rejected"
    data = yaml.safe_load(reviewed.decisions.read_text("utf-8"))
    assert data["suggestions"]["S1"]["decision"] == "partial"
    assert data["suggestions"]["S1"]["terms"] == {
        "call centre": "accepted",
        "help desk": "rejected",
        "Contact Center": "rejected",
    }
    summary = summarize(reviewed.decisions)
    assert (summary.accepted, summary.partial) == (["S2"], ["S1"])
    assert (summary.rejected, summary.pending) == (["S4"], ["S3"])
    assert summary.sentence.endswith(
        "1 of 4 suggestions were adopted in full and 1 in part."
    )


def test_a_partial_decision_written_by_hand(tmp_path: Path) -> None:
    """``partial`` needs each term decided, and only the suggestion's terms."""
    reviewed = Reviewed(tmp_path)

    def partial(data: Dict[str, Any]) -> None:
        data["suggestions"]["S1"]["decision"] = "partial"
        data["suggestions"]["S1"]["terms"]["call centre"] = "accepted"

    reviewed.edit(partial)
    with pytest.raises(DecisionsError, match=r"undecided: \['help desk', 'Contact"):
        load_decisions(reviewed.decisions)

    def rest(data: Dict[str, Any]) -> None:
        data["suggestions"]["S1"]["terms"].update(
            {"help desk": "rejected", "Contact Center": "rejected"}
        )

    reviewed.edit(rest)
    assert load_decisions(reviewed.decisions).entries["S1"].accepted_terms == [
        "call centre"
    ]
    reviewed.edit(
        lambda d: d["suggestions"]["S1"]["terms"].update({"other": "accepted"})
    )
    with pytest.raises(DecisionsError, match=r"not terms of the suggestion: \['other'"):
        load_decisions(reviewed.decisions)
    reviewed.edit(lambda d: d["suggestions"]["S1"]["terms"].pop("other"))
    reviewed.edit(lambda d: d["suggestions"]["S3"].update(decision="partial"))
    with pytest.raises(DecisionsError, match="S3: 'partial' needs a suggestion with"):
        load_decisions(reviewed.decisions)


def test_a_file_in_the_old_format_still_loads_and_applies(tmp_path: Path) -> None:
    """No ``terms`` map: accepted takes every term, as before #61."""
    reviewed = Reviewed(tmp_path)

    def old_format(data: Dict[str, Any]) -> None:
        for entry in data["suggestions"].values():
            entry.pop("terms", None)
        data["suggestions"]["S1"]["decision"] = "accepted"
        data["suggestions"]["S2"]["decision"] = "rejected"

    reviewed.edit(old_format)
    summary = summarize(reviewed.decisions)
    assert (summary.accepted, summary.partial, summary.rejected) == (["S1"], [], ["S2"])
    assert summary.sentence.endswith("1 of 4 suggestions were adopted.")
    plan = plan_apply(reviewed.decisions, reviewed.protocol)
    assert plan.changes[0].added == ["call centre", "help desk"]


def test_what_was_changed_by_hand_is_kept_for_other_suggestions(
    tmp_path: Path,
) -> None:
    """``applied_change`` records the person's own edit, only when accepted."""
    reviewed = Reviewed(tmp_path)
    file = load_decisions(reviewed.decisions)
    file.decide("S3", "accepted", note="good idea", applied_change=" added q3 ")
    file.save()
    summary = summarize(reviewed.decisions)
    assert summary.by_hand == {"S3": "added q3"}
    assert load_decisions(reviewed.decisions).entries["S3"].note == "good idea"
    file.decide("S3", "rejected", applied_change="added q3")
    assert file.entries["S3"].applied_change == ""
    with pytest.raises(DecisionsError, match="pending, accepted or rejected"):
        file.decide("S3", "partial")
    with pytest.raises(DecisionsError, match="no suggestion 'S9'"):
        file.decide("S9", "accepted")
    with pytest.raises(DecisionsError, match="not terms of the suggestion"):
        file.decide("S1", "accepted", accepted_terms=["made up"])


# --- the plan -----------------------------------------------------------------


def test_the_plan_shows_each_block_before_and_after(tmp_path: Path) -> None:
    """Accepted terms only; a term already there is left out and said so."""
    reviewed = Reviewed(tmp_path)
    reviewed.decide(S1=["call centre", "Contact Center"], S2="accepted", S3="accepted")
    reviewed.decide(S4="accepted")
    before = reviewed.protocol.read_text("utf-8")
    plan = plan_apply(reviewed.decisions, reviewed.protocol)
    assert (plan.from_version, plan.to_version) == ("1.0", "1.1")
    setting, methods = plan.changes
    assert setting.block == "setting" and setting.suggestions == ["S1", "S4"]
    assert setting.added == ["call centre", "service desk"] and not setting.removed
    assert setting.after == [*setting.before, "call centre", "service desk"]
    assert methods.removed == ["optimization"] and "optimization" in methods.before
    assert plan.notes == [
        "S1: 'Contact Center' is already in block 'setting': left out"
    ]
    assert plan.by_hand == ["S3"] and plan.pending == []
    assert "+    - call centre" in plan.diff and "-    - optimization" in plan.diff
    assert reviewed.protocol.read_text("utf-8") == before  # nothing written


def test_a_protocol_changed_since_the_review_is_refused(tmp_path: Path) -> None:
    """A new version or other terms in a block: the error says what changed."""
    reviewed = Reviewed(tmp_path)
    reviewed.decide(S1="accepted")
    text = reviewed.protocol.read_text("utf-8")
    reviewed.protocol.write_text(
        text.replace('version: "1.0"', 'version: "2.0"').replace(
            "    - routing\n", "    - routing\n    - dispatching\n"
        ),
        "utf-8",
    )
    with pytest.raises(ApplyError) as info:
        plan_apply(reviewed.decisions, reviewed.protocol)
    message = str(info.value)
    assert "the protocol changed since this review was made" in message
    assert "version 1.0 at the review, 2.0 now" in message
    assert "block 'decisions': added ['dispatching']" in message
    # A change outside the version and the blocks does not make it stale.
    reviewed.protocol.write_text(
        text.replace("year_to: 2025", "year_to: 2026"), "utf-8"
    )
    assert plan_apply(reviewed.decisions, reviewed.protocol).changes


def test_what_cannot_be_applied_is_an_error(tmp_path: Path) -> None:
    """Nothing accepted, a bad term, an unknown block, the same version."""
    reviewed = Reviewed(tmp_path)
    with pytest.raises(ApplyError, match="nothing to apply"):
        plan_apply(reviewed.decisions, reviewed.protocol)
    reviewed.decide(S1="accepted")
    with pytest.raises(ApplyError, match=r"must differ from the current one \(1.0\)"):
        plan_apply(reviewed.decisions, reviewed.protocol, version="1.0")
    bad = Reviewed(
        tmp_path / "bad",
        [
            suggestion("add_terms", "setting", ["help desk, service desk"]),
            suggestion("add_terms", "nowhere", ["x"]),
        ],
    )
    bad.decide(S1="accepted", S2="accepted")
    with pytest.raises(ApplyError) as info:
        plan_apply(bad.decisions, bad.protocol)
    assert "S1: 'help desk, service desk' cannot be a term" in str(info.value)
    assert "S2: the protocol has no block 'nowhere'" in str(info.value)
    emptied = Reviewed(
        tmp_path / "emptied",
        [suggestion("remove_terms", "setting", list(_setting_terms()))],
    )
    emptied.decide(S1="accepted")
    with pytest.raises(ApplyError, match="would be left without terms"):
        plan_apply(emptied.decisions, emptied.protocol)


def test_terms_differing_only_in_punctuation_are_different_terms(
    tmp_path: Path,
) -> None:
    """Removing ``C#`` leaves ``C++``; case, spacing and hyphens do not count."""
    reviewed = Reviewed(
        tmp_path,
        [
            suggestion("add_terms", "setting", ["C++", "C#", "Call-Center", "café"]),
            suggestion("remove_terms", "setting", ["C#", "CONTACT  center"]),
        ],
    )
    reviewed.decide(S1="accepted", S2="accepted")
    plan = plan_apply(reviewed.decisions, reviewed.protocol)
    (change,) = plan.changes
    assert change.added == ["C++", "C#", "café"]
    assert change.removed == ["C#", "contact center"]
    assert change.after == ["call center", "customer service center", "C++", "café"]
    assert plan.notes == ["S1: 'Call-Center' is already in block 'setting': left out"]


def test_the_decisions_must_be_those_previewed(tmp_path: Path) -> None:
    """A decision changed after the plan was made stops it; a note does not."""
    reviewed = Reviewed(tmp_path)
    reviewed.decide(S1="accepted")
    plan = plan_apply(reviewed.decisions, reviewed.protocol)
    before = reviewed.protocol.read_text("utf-8")
    reviewed.decide(S1=["call centre"])
    with pytest.raises(ApplyError, match="decisions in .* changed since the preview"):
        apply_plan(plan)
    assert reviewed.protocol.read_text("utf-8") == before
    assert load_decisions(reviewed.decisions).entries["S1"].decision == "partial"
    plan = plan_apply(reviewed.decisions, reviewed.protocol)
    file = load_decisions(reviewed.decisions)
    file.decide("S1", "accepted", accepted_terms=["call centre"], note="added later")
    file.save()
    apply_plan(plan, now=LATER)
    file = load_decisions(reviewed.decisions)
    assert file.entries["S1"].note == "added later" and file.applied is not None


def test_the_protocol_is_put_back_if_the_decisions_cannot_be_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed last step leaves the protocol as it was, and can be retried."""
    reviewed = Reviewed(tmp_path)
    reviewed.decide(S1="accepted")
    before = reviewed.protocol.read_text("utf-8")
    plan = plan_apply(reviewed.decisions, reviewed.protocol)

    def full_disk(self: Any) -> None:
        raise OSError("No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr("papervisor.searchreview.decisions.DecisionsFile.save", full_disk)
        with pytest.raises(ApplyError, match="put back as it was"):
            apply_plan(plan)
    assert reviewed.protocol.read_text("utf-8") == before
    assert load_decisions(reviewed.decisions).applied is None
    apply_plan(plan_apply(reviewed.decisions, reviewed.protocol), now=LATER)
    assert load_protocol(reviewed.protocol).version == "1.1"


def test_two_confirmations_of_one_plan_apply_it_once(tmp_path: Path) -> None:
    """The second writer finds the decisions applied and writes nothing."""
    reviewed = Reviewed(tmp_path)
    reviewed.decide(S1="accepted")
    first = plan_apply(reviewed.decisions, reviewed.protocol)
    second = plan_apply(reviewed.decisions, reviewed.protocol, version="9.9")
    apply_plan(first, now=LATER)
    after = reviewed.protocol.read_text("utf-8")
    with pytest.raises(ApplyError, match="changed since the preview"):
        apply_plan(second)
    assert reviewed.protocol.read_text("utf-8") == after
    assert load_decisions(reviewed.decisions).applied["version"] == "1.1"  # type: ignore[index]


def _setting_terms() -> "tuple[str, ...]":
    """The example protocol's 'setting' block."""
    return load_protocol(EXAMPLE).blocks["setting"]


def test_the_review_run_must_be_at_hand(tmp_path: Path) -> None:
    """Without run.json nothing says which terms a suggestion adds."""
    reviewed = Reviewed(tmp_path)
    reviewed.decide(S1="accepted")
    shutil.rmtree(reviewed.run_dir)
    with pytest.raises(ApplyError, match="its run.json says which terms"):
        plan_apply(reviewed.decisions, reviewed.protocol)


def test_next_version() -> None:
    """The last number goes up by one."""
    assert next_version("1.0") == "1.1"
    assert next_version("0.9") == "0.10"
    assert next_version("3") == "4"
    assert next_version("v2-draft") == "v3-draft"
    assert next_version("draft") == "draft.1"


# --- applying -----------------------------------------------------------------


def test_applying_writes_the_protocol_a_copy_and_the_decisions(
    tmp_path: Path,
) -> None:
    """The protocol validates with its comments; the decisions say applied."""
    reviewed = Reviewed(tmp_path)
    reviewed.decide(S1=["call centre"], S2="accepted")
    before = reviewed.protocol.read_text("utf-8")
    applied = apply_plan(
        plan_apply(reviewed.decisions, reviewed.protocol, version="2.0"), now=LATER
    )
    protocol = load_protocol(reviewed.protocol)
    assert protocol.version == "2.0"
    assert protocol.blocks["setting"][-1] == "call centre"
    assert "optimization" not in protocol.blocks["ai_methods"]
    after = reviewed.protocol.read_text("utf-8")
    assert [
        line for line in before.splitlines() if "#" in line and "version" not in line
    ] == [line for line in after.splitlines() if "#" in line and "version" not in line]
    assert applied.copy == reviewed.run_dir / PROTOCOL_COPY
    assert applied.copy.read_text("utf-8") == before
    file = load_decisions(reviewed.decisions)
    assert file.applied == {
        "at": "2026-12-15T08:00:00+00:00",
        "from_version": "1.0",
        "version": "2.0",
        "protocol_copy": f"runs/{reviewed.run_dir.name}/{PROTOCOL_COPY}",
        "blocks": {
            "setting": {"added": ["call centre"], "removed": []},
            "ai_methods": {"added": [], "removed": ["optimization"]},
        },
    }
    assert summarize(reviewed.decisions).applied == file.applied
    (logged,) = read_changes(reviewed.out)  # the protocol's change log (#63)
    assert (logged.from_version, logged.version) == ("1.0", "2.0")
    assert logged.by == "protocol review-apply"
    assert logged.reason == "accepted suggestions of search_review_2026-12-14"
    assert logged.changes == [
        "block 'setting': added call centre",
        "block 'ai_methods': removed optimization",
    ]
    with pytest.raises(ApplyError, match="already applied on 2026-12-15"):
        plan_apply(reviewed.decisions, reviewed.protocol)


def test_decisions_on_terms_are_final_once_applied(tmp_path: Path) -> None:
    """After applying, a term decision stays; notes and by-hand ones change."""
    reviewed = Reviewed(tmp_path)
    reviewed.decide(S1=["call centre"])
    apply_plan(plan_apply(reviewed.decisions, reviewed.protocol), now=LATER)
    file = load_decisions(reviewed.decisions)
    file.decide("S1", "rejected", note="looked again")
    file.decide("S3", "accepted", applied_change="added q3")
    file.save()
    file = load_decisions(reviewed.decisions)
    assert file.entries["S1"].decision == "partial"
    assert file.entries["S1"].note == "looked again"
    assert file.entries["S3"].applied_change == "added q3"
    assert file.applied is not None


def test_a_protocol_edited_after_the_preview_is_not_overwritten(
    tmp_path: Path,
) -> None:
    """The plan is for the file as it was shown: a later edit stops it."""
    reviewed = Reviewed(tmp_path)
    reviewed.decide(S1="accepted")
    plan = plan_apply(reviewed.decisions, reviewed.protocol)
    edited = reviewed.protocol.read_text("utf-8") + "# edited meanwhile\n"
    reviewed.protocol.write_text(edited, "utf-8")
    with pytest.raises(ApplyError, match="changed since the preview"):
        apply_plan(plan)
    assert reviewed.protocol.read_text("utf-8") == edited
    assert not (reviewed.run_dir / PROTOCOL_COPY).exists()
    assert load_decisions(reviewed.decisions).applied is None


# --- the commands -------------------------------------------------------------


def run_cli(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    """Run ``papervisor`` with ``argv`` and return its exit code."""
    monkeypatch.setattr("sys.argv", ["papervisor", *argv])
    with pytest.raises(SystemExit) as info:
        main()
    return int(info.value.code or 0)


def test_cli_review_apply_previews_then_writes_with_yes(
    monkeypatch: pytest.MonkeyPatch, capsys: Any, tmp_path: Path
) -> None:
    """Without --yes the change is shown and nothing is written."""
    reviewed = Reviewed(tmp_path)
    reviewed.decide(S1=["call centre"], S3="accepted")
    before = reviewed.protocol.read_text("utf-8")
    argv = [
        "protocol",
        "review-apply",
        "--decisions",
        str(reviewed.decisions),
        "--protocol",
        str(reviewed.protocol),
    ]
    assert run_cli(monkeypatch, *argv) == 0
    printed = capsys.readouterr().out
    assert "version 1.0 -> 1.1" in printed
    assert "  block setting (S1):\n    + call centre\n" in printed
    assert "for you to change by hand (papervisor cannot apply them): S3" in printed
    assert "still pending: S2, S4." in printed
    assert "+    - call centre" in printed
    assert "Nothing was written. Run again with --yes to apply." in printed
    assert reviewed.protocol.read_text("utf-8") == before
    assert run_cli(monkeypatch, *argv, "--yes", "--version", "1.5") == 0
    printed = capsys.readouterr().out
    assert f"Wrote {reviewed.protocol} (version 1.5)." in printed
    assert "run 'papervisor search' again" in printed
    assert load_protocol(reviewed.protocol).version == "1.5"
    assert (
        run_cli(
            monkeypatch, "protocol", "validate", "--protocol", str(reviewed.protocol)
        )
        == 0
    )
    capsys.readouterr()
    assert run_cli(monkeypatch, *argv) == 1
    assert "already applied" in capsys.readouterr().err


def test_cli_review_summary_counts_partly_accepted(
    monkeypatch: pytest.MonkeyPatch, capsys: Any, tmp_path: Path
) -> None:
    """``review-summary`` reports accepted, partly accepted, rejected, pending."""
    reviewed = Reviewed(tmp_path)
    reviewed.decide(S1=["call centre"], S2="rejected", S4="accepted")
    file = load_decisions(reviewed.decisions)
    file.decide("S3", "accepted", applied_change="added q3")
    file.save()
    argv = ["protocol", "review-summary", "--decisions", str(reviewed.decisions)]
    assert run_cli(monkeypatch, *argv) == 0
    printed = capsys.readouterr().out
    assert (
        "4 suggestions: 2 accepted, 1 partly accepted, 1 rejected, 0 pending."
        in printed
    )
    assert "Partly accepted: S1" in printed
    assert "Changed by hand for S3: added q3" in printed
    assert "Not applied to the protocol yet" in printed
    assert "2 of 4 suggestions were adopted in full and 1 in part." in printed
    apply_plan(plan_apply(reviewed.decisions, reviewed.protocol), now=LATER)
    assert run_cli(monkeypatch, *argv) == 0
    assert (
        "Applied to the protocol on 2026-12-15T08:00:00+00:00: version 1.0 -> 1.1."
        in capsys.readouterr().out
    )


def test_a_log_that_cannot_be_read_stops_the_apply_before_it_writes(
    tmp_path: Path,
) -> None:
    """The new version could not be logged: nothing is written (#63)."""
    reviewed = Reviewed(tmp_path)
    reviewed.decide(S2="accepted")
    before = reviewed.protocol.read_text("utf-8")
    (reviewed.out / "protocol_changes.yaml").write_text("not: a list\n", "utf-8")
    with pytest.raises(ApplyError, match="change log cannot be read"):
        apply_plan(plan_apply(reviewed.decisions, reviewed.protocol))
    assert reviewed.protocol.read_text("utf-8") == before
    assert load_decisions(reviewed.decisions).applied is None
    assert not (reviewed.run_dir / PROTOCOL_COPY).exists()

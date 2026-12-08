"""Tests for the SARIF 2.1.0 writer.

The point of this module is that a forge can read the output. So these tests assert the
shape the SARIF schema requires rather than the shape sodbreak finds convenient. A
``ruleIndex`` that points at the wrong rule, or a ``kind`` that calls a failure a pass,
produces a document a viewer accepts and a reviewer misreads. That is the failure worth
catching here.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from sodbreak import __version__
from sodbreak.models.council import Citation, Verdict
from sodbreak.models.score import ComplianceStatus, Exemption
from sodbreak.models.target import EvidenceSpec, Target, TargetStatus
from sodbreak.sarif import (
    INFORMATION_URI,
    SARIF_SCHEMA,
    SARIF_VERSION,
    TOOL_NAME,
    default_level,
    location_for,
    result_for,
    result_level,
    rule_for,
    rule_name,
    sarif_log,
)

PASS_LEVEL = 4


def make_target(
    target_id: str = "owasp-a03-injection",
    *,
    tags: list[str] | None = None,
    references: list[str] | None = None,
    edition: str | None = "2021",
    body: str = "Look for a formatted SQL string.",
) -> Target:
    """Build one target to describe as a rule.

    :param target_id: The target id.
    :param tags: The target tags.
    :param references: The reference URLs.
    :param edition: The policy edition.
    :param body: The markdown guidance.
    :returns: The target.
    """
    return Target(
        id=target_id,
        title="Injection",
        description="Reject untrusted input before it reaches a query.",
        maturity=3,
        status=TargetStatus.ENFORCED,
        edition=edition,
        tags=tags if tags is not None else ["security"],
        references=references if references is not None else ["https://owasp.org/Top10/"],
        evidence=EvidenceSpec(globs=["src/**/*.py"]),
        rubric={1: "nothing", 2: "a little", 3: "some", 4: "most", 5: "all"},
        body=body,
    )


def make_verdict(
    target_id: str = "owasp-a03-injection",
    *,
    level: int = 2,
    status: ComplianceStatus = ComplianceStatus.FAIL,
    citations: list[Citation] | None = None,
    exemption: Exemption | None = None,
    evidence_hash: str = "sha256:abc",
    reason: str = "A formatted string reaches the cursor.",
) -> Verdict:
    """Build one verdict to report as a result.

    :param target_id: The target it judged.
    :param level: The rubric level.
    :param status: The compliance status.
    :param citations: The quoted evidence.
    :param exemption: The live exemption, when one applies.
    :param evidence_hash: The content hash of the evidence pack.
    :param reason: The president's rationale.
    :returns: The verdict.
    """
    return Verdict(
        target_id=target_id,
        council_id=f"cy-1-{target_id}",
        cycle_id="cy-1",
        level=level,
        council_score=(level - 1) * 25,
        status=status,
        reason=reason,
        recommendations=["Use a parameterized query."],
        citations=citations if citations is not None else [Citation(path="src/db.py", line=12)],
        exemption=exemption,
        evidence_hash=evidence_hash,
        spread_r1=1.5,
        spread_final=0.5,
    )


def only_result(document: dict[str, Any]) -> dict[str, Any]:
    """Return the one result in a document, and fail when there is not exactly one.

    :param document: The SARIF document.
    :returns: The result object.
    """
    results = document["runs"][0]["results"]
    assert len(results) == 1
    return results[0]


class TestTheRuleName:
    """SARIF asks for a stable identifier a person can read."""

    def test_a_target_id_becomes_pascal_case(self) -> None:
        assert rule_name("owasp-a03-injection") == "OwaspA03Injection"

    def test_an_underscore_separates_too(self) -> None:
        assert rule_name("no_secrets_in_repo") == "NoSecretsInRepo"

    def test_an_empty_segment_drops_out(self) -> None:
        """A double separator would otherwise leave an empty capitalize call in the join."""
        assert rule_name("zen--simple") == "ZenSimple"


class TestTheDefaultLevel:
    """A viewer that groups rules reads the default rather than the per result level."""

    def test_a_security_target_defaults_to_error(self) -> None:
        assert default_level(make_target()) == "error"

    def test_any_other_target_defaults_to_warning(self) -> None:
        assert default_level(make_target(tags=["style"])) == "warning"


class TestTheResultLevel:
    """The gap to the pass level sets the severity, so a reviewer can triage."""

    def test_a_pass_reports_no_level(self) -> None:
        verdict = make_verdict(level=5, status=ComplianceStatus.PASS)
        assert result_level(verdict, PASS_LEVEL) == "none"

    def test_an_exemption_reports_no_level(self) -> None:
        """An exempt target is a recorded decision, not a finding a reviewer must act on."""
        verdict = make_verdict(level=1, status=ComplianceStatus.EXEMPT)
        assert result_level(verdict, PASS_LEVEL) == "none"

    def test_one_level_short_reports_a_warning(self) -> None:
        assert result_level(make_verdict(level=3), PASS_LEVEL) == "warning"

    def test_two_levels_short_reports_an_error(self) -> None:
        assert result_level(make_verdict(level=2), PASS_LEVEL) == "error"

    def test_a_failure_at_or_above_the_pass_level_reports_a_note(self) -> None:
        """A council may fail a target it scored highly, and the level must not invert."""
        assert result_level(make_verdict(level=5), PASS_LEVEL) == "note"


class TestTheLocation:
    """A citation is what makes a finding actionable in a pull request."""

    def test_a_path_alone_carries_no_region(self) -> None:
        location = location_for(Citation(path="src/db.py"))
        assert location["physicalLocation"]["artifactLocation"]["uri"] == "src/db.py"
        assert "region" not in location["physicalLocation"]

    def test_a_line_becomes_a_start_line(self) -> None:
        location = location_for(Citation(path="src/db.py", line=12))
        assert location["physicalLocation"]["region"] == {"startLine": 12}

    def test_a_quote_becomes_a_snippet(self) -> None:
        location = location_for(Citation(path="src/db.py", line=12, quote="f'SELECT {name}'"))
        region = location["physicalLocation"]["region"]
        assert region["snippet"] == {"text": "f'SELECT {name}'"}

    def test_a_quote_with_no_line_carries_no_snippet(self) -> None:
        """The snippet sits inside the region, and the schema puts the region on a line."""
        location = location_for(Citation(path="src/db.py", quote="anything"))
        assert "region" not in location["physicalLocation"]


class TestTheRule:
    """One target becomes one reporting descriptor."""

    def test_the_rule_carries_the_target_id_and_name(self) -> None:
        rule = rule_for(make_target())
        assert rule["id"] == "owasp-a03-injection"
        assert rule["name"] == "OwaspA03Injection"

    def test_the_rubric_becomes_the_help_text(self) -> None:
        """A reviewer needs the anchors to judge whether the level is right."""
        rule = rule_for(make_target())
        assert "all" in rule["help"]["text"]

    def test_the_body_becomes_the_help_markdown(self) -> None:
        rule = rule_for(make_target())
        assert rule["help"]["markdown"] == "Look for a formatted SQL string."

    def test_an_empty_body_adds_no_markdown(self) -> None:
        rule = rule_for(make_target(body=""))
        assert "markdown" not in rule["help"]

    def test_the_first_reference_becomes_the_help_uri(self) -> None:
        assert rule_for(make_target())["helpUri"] == "https://owasp.org/Top10/"

    def test_no_reference_means_no_help_uri(self) -> None:
        assert "helpUri" not in rule_for(make_target(references=[]))

    def test_the_properties_carry_the_maturity_and_the_status(self) -> None:
        properties = rule_for(make_target())["properties"]
        assert properties["maturity"] == 3
        assert properties["targetStatus"] == "Enforced"
        assert properties["tags"] == ["security"]
        assert properties["edition"] == "2021"

    def test_no_edition_means_no_edition_property(self) -> None:
        assert "edition" not in rule_for(make_target(edition=None))["properties"]


class TestTheResult:
    """One verdict becomes one result."""

    def test_a_failure_reports_kind_fail(self) -> None:
        result = result_for(make_verdict(), rule_index=0, pass_level=PASS_LEVEL)
        assert result["kind"] == "fail"
        assert result["level"] == "error"

    def test_a_pass_reports_kind_pass_with_no_level(self) -> None:
        """GitHub hides a passing result, and a wrong kind would show every target as a bug."""
        verdict = make_verdict(level=5, status=ComplianceStatus.PASS)
        result = result_for(verdict, rule_index=0, pass_level=PASS_LEVEL)
        assert result["kind"] == "pass"
        assert result["level"] == "none"

    def test_the_rule_index_is_carried_through(self) -> None:
        result = result_for(make_verdict(), rule_index=3, pass_level=PASS_LEVEL)
        assert result["ruleIndex"] == 3

    def test_the_message_names_the_level_and_the_pass_level(self) -> None:
        text = result_for(make_verdict(), rule_index=0, pass_level=PASS_LEVEL)["message"]["text"]
        assert "rubric level 2 of 5" in text
        assert "A pass needs level 4." in text
        assert "A formatted string reaches the cursor." in text

    def test_an_empty_reason_leaves_the_message_tidy(self) -> None:
        text = result_for(make_verdict(reason="  "), rule_index=0, pass_level=PASS_LEVEL)[
            "message"
        ]["text"]
        assert text.endswith("A pass needs level 4.")

    def test_an_exempt_verdict_says_so_in_the_message(self) -> None:
        verdict = make_verdict(
            status=ComplianceStatus.EXEMPT,
            exemption=Exemption(reason="A third party owns the query layer.", approved_by="cha"),
        )
        text = result_for(verdict, rule_index=0, pass_level=PASS_LEVEL)["message"]["text"]
        assert "is exempt at rubric level 2 of 5." in text

    def test_an_exemption_becomes_a_suppression(self) -> None:
        """A suppression is how SARIF says a finding is known and accepted."""
        verdict = make_verdict(
            status=ComplianceStatus.EXEMPT,
            exemption=Exemption(reason="A third party owns the query layer.", approved_by="cha"),
        )
        result = result_for(verdict, rule_index=0, pass_level=PASS_LEVEL)
        suppression = result["suppressions"][0]
        assert suppression["kind"] == "external"
        assert suppression["justification"] == "A third party owns the query layer."
        assert suppression["properties"]["approvedBy"] == "cha"

    def test_no_exemption_means_no_suppressions_key(self) -> None:
        assert "suppressions" not in result_for(make_verdict(), rule_index=0, pass_level=PASS_LEVEL)

    def test_the_evidence_hash_becomes_a_partial_fingerprint(self) -> None:
        """A fingerprint is how a forge tracks one finding across two scans."""
        result = result_for(make_verdict(), rule_index=0, pass_level=PASS_LEVEL)
        assert result["partialFingerprints"] == {"sodbreakEvidenceHash/v1": "sha256:abc"}

    def test_an_empty_hash_adds_no_fingerprint(self) -> None:
        result = result_for(make_verdict(evidence_hash=""), rule_index=0, pass_level=PASS_LEVEL)
        assert "partialFingerprints" not in result

    def test_a_verdict_with_no_citation_carries_an_empty_locations_array(self) -> None:
        """The empty array is the documented choice. It makes an uncited verdict visible."""
        result = result_for(make_verdict(citations=[]), rule_index=0, pass_level=PASS_LEVEL)
        assert result["locations"] == []

    def test_the_properties_carry_the_spread_and_the_recommendations(self) -> None:
        properties = result_for(make_verdict(), rule_index=0, pass_level=PASS_LEVEL)["properties"]
        assert properties["spreadRoundOne"] == pytest.approx(1.5)
        assert properties["spreadFinal"] == pytest.approx(0.5)
        assert properties["recommendations"] == ["Use a parameterized query."]
        assert properties["cached"] is False


class TestTheDocument:
    """The whole log, which is what a forge ingests."""

    def test_the_schema_and_the_version_are_declared(self) -> None:
        document = sarif_log([make_verdict()], targets=[make_target()], pass_level=PASS_LEVEL)
        assert document["$schema"] == SARIF_SCHEMA
        assert document["version"] == SARIF_VERSION

    def test_the_driver_names_sodbreak_and_its_version(self) -> None:
        document = sarif_log([make_verdict()], targets=[make_target()], pass_level=PASS_LEVEL)
        driver = document["runs"][0]["tool"]["driver"]
        assert driver["name"] == TOOL_NAME
        assert driver["version"] == __version__
        assert driver["informationUri"] == INFORMATION_URI

    def test_only_a_reported_target_becomes_a_rule(self) -> None:
        """A rule nobody reported would read as a control that passed."""
        document = sarif_log(
            [make_verdict()],
            targets=[make_target(), make_target("zen-simple", tags=["style"])],
            pass_level=PASS_LEVEL,
        )
        rules = document["runs"][0]["tool"]["driver"]["rules"]
        assert [rule["id"] for rule in rules] == ["owasp-a03-injection"]

    def test_a_verdict_with_no_matching_target_drops_out(self) -> None:
        """A renamed target would otherwise point a result at a rule index that is absent."""
        document = sarif_log(
            [make_verdict("gone-away"), make_verdict()],
            targets=[make_target()],
            pass_level=PASS_LEVEL,
        )
        assert only_result(document)["ruleId"] == "owasp-a03-injection"

    def test_two_verdicts_on_one_target_share_one_rule(self) -> None:
        """Improve and Observe both score, and a duplicate rule id is invalid SARIF."""
        document = sarif_log(
            [make_verdict(), make_verdict(level=4)],
            targets=[make_target()],
            pass_level=PASS_LEVEL,
        )
        run = document["runs"][0]
        assert len(run["tool"]["driver"]["rules"]) == 1
        assert [result["ruleIndex"] for result in run["results"]] == [0, 0]

    def test_every_rule_index_points_at_its_own_rule(self) -> None:
        targets = [make_target("zen-simple", tags=["style"]), make_target()]
        verdicts = [make_verdict(), make_verdict("zen-simple")]
        run = sarif_log(verdicts, targets=targets, pass_level=PASS_LEVEL)["runs"][0]
        rules = run["tool"]["driver"]["rules"]
        for result in run["results"]:
            assert rules[result["ruleIndex"]]["id"] == result["ruleId"]

    def test_the_invocation_records_the_pass_level(self) -> None:
        """The level is what turned a rubric number into a pass, so the document carries it."""
        run = sarif_log([make_verdict()], targets=[make_target()], pass_level=3)["runs"][0]
        invocation = run["invocations"][0]
        assert invocation["executionSuccessful"] is True
        assert invocation["properties"]["passLevel"] == 3
        assert invocation["endTimeUtc"].endswith("Z")

    def test_the_cycle_id_becomes_the_automation_id(self) -> None:
        """GitHub reads the automation id as the category, so two cycles do not collide."""
        run = sarif_log(
            [make_verdict()], targets=[make_target()], pass_level=PASS_LEVEL, cycle_id="cy-1"
        )["runs"][0]
        assert run["automationDetails"] == {"id": "sodbreak/cy-1"}

    def test_no_cycle_id_means_no_automation_details(self) -> None:
        run = sarif_log([make_verdict()], targets=[make_target()], pass_level=PASS_LEVEL)["runs"][0]
        assert "automationDetails" not in run

    def test_the_repository_becomes_version_control_provenance(self) -> None:
        run = sarif_log(
            [make_verdict()],
            targets=[make_target()],
            pass_level=PASS_LEVEL,
            repository_uri="https://github.com/chalbersma/sodbreak",
            revision="sodbreak/SOD-1-fix",
        )["runs"][0]
        provenance = run["versionControlProvenance"][0]
        assert provenance["repositoryUri"] == "https://github.com/chalbersma/sodbreak"
        assert provenance["revisionId"] == "sodbreak/SOD-1-fix"

    def test_a_repository_with_no_revision_omits_the_revision_id(self) -> None:
        run = sarif_log(
            [make_verdict()],
            targets=[make_target()],
            pass_level=PASS_LEVEL,
            repository_uri="https://github.com/chalbersma/sodbreak",
        )["runs"][0]
        assert "revisionId" not in run["versionControlProvenance"][0]

    def test_no_repository_means_no_provenance(self) -> None:
        run = sarif_log([make_verdict()], targets=[make_target()], pass_level=PASS_LEVEL)["runs"][0]
        assert "versionControlProvenance" not in run

    def test_an_empty_scorecard_still_produces_a_valid_run(self) -> None:
        """A cycle that scored nothing must write a document, not a half built one."""
        run = sarif_log([], targets=[make_target()], pass_level=PASS_LEVEL)["runs"][0]
        assert run["results"] == []
        assert run["tool"]["driver"]["rules"] == []

    def test_the_whole_document_serializes_to_json(self) -> None:
        """Every value has to survive ``json.dumps``, because that is how it reaches a forge."""
        document = sarif_log(
            [make_verdict(), make_verdict("zen-simple", status=ComplianceStatus.PASS, level=5)],
            targets=[make_target(), make_target("zen-simple", tags=["style"])],
            pass_level=PASS_LEVEL,
            cycle_id="cy-1",
            repository_uri="https://github.com/chalbersma/sodbreak",
        )
        assert json.loads(json.dumps(document)) == document

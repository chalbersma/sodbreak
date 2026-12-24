"""SARIF 2.1.0 output for a cycle scorecard.

This module exists so the findings land where the review already happens. The Act stage
opens a pull request. GitHub code scanning and Bitbucket both read SARIF. So a reviewer
sees the council verdicts beside the diff, and sodbreak needs no custom review UI.

The mapping is short, because a compliance scan is what SARIF was designed for.

=============================  ==============================================
sodbreak                       SARIF
=============================  ==============================================
a target                       a ``rule`` under ``tool.driver.rules``
a verdict                      a ``result``
the rubric level               the result ``level``, through :func:`result_level`
a pass                         ``kind: "pass"`` with ``level: "none"``
an exemption                   a ``suppressions`` entry with the justification
a citation                     a ``location`` with a file and a line
the evidence hash              a ``partialFingerprints`` entry
=============================  ==============================================

Two choices need stating, because neither is forced by the schema.

The document is hand written. ``sarif-om`` last shipped in 2019, and the schema is plain
JSON. A stale dependency for one dictionary is a net loss.

A verdict with no citation carries an empty ``locations`` array. The schema gives that
array exactly one meaning: the result has no location. A viewer may then show the result
against the whole repository, or not show it at all. That is a visible cost of a council
that reports a level without quoting the evidence, and hiding the cost would remove the
pressure to cite.

:var SARIF_VERSION: The schema version this module writes.
:var SARIF_SCHEMA: The published schema URL the document points at.
:var TOOL_NAME: The driver name a viewer shows.
:var INFORMATION_URI: The project URL the driver carries.
"""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING, Any

from sodbreak import __version__
from sodbreak.models.score import MAX_LEVEL, ComplianceStatus

if TYPE_CHECKING:  # pragma: no cover - import only for the type checker
    from collections.abc import Iterable, Sequence

    from sodbreak.models.council import Citation, Verdict
    from sodbreak.models.target import Target

__all__ = [
    "INFORMATION_URI",
    "SARIF_SCHEMA",
    "SARIF_VERSION",
    "TOOL_NAME",
    "default_level",
    "location_for",
    "result_for",
    "result_level",
    "rule_for",
    "rule_name",
    "sarif_log",
]

#: The schema version this module writes. OASIS published it as an errata release.
SARIF_VERSION = "2.1.0"

#: The published schema URL. A viewer reads it to validate the document.
SARIF_SCHEMA = (
    "https://docs.oasis-open.org/sarif/sarif/v2.1.0/errata01/os/schemas/sarif-schema-2.1.0.json"
)

#: The driver name a viewer shows beside every finding.
TOOL_NAME = "sodbreak"

#: The project URL the driver carries.
INFORMATION_URI = "https://github.com/chalbersma/sodbreak"

#: How far below the pass level a failure has to sit before it reports as an error.
_ERROR_GAP = 2

#: The tag that makes a target report an error rather than a warning by default.
_SECURITY_TAG = "security"


def rule_name(target_id: str) -> str:
    """Build the opaque rule name from a target id.

    SARIF asks for a stable identifier a person can read. The id is already stable and
    already readable, so this only drops the separators.

    :param target_id: The target id, such as ``owasp-a03-injection``.
    :returns: The name, such as ``OwaspA03Injection``.
    """
    return "".join(part.capitalize() for part in target_id.replace("_", "-").split("-") if part)


def default_level(target: Target) -> str:
    """Return the level a failure of one target reports by default.

    A security target reports an error. Every other target reports a warning. The
    per result level in :func:`result_level` overrides this, so the default only matters to
    a viewer that groups the rules.

    :param target: The target the rule describes.
    :returns: ``"error"`` or ``"warning"``.
    """
    return "error" if _SECURITY_TAG in target.tags else "warning"


def result_level(verdict: Verdict, pass_level: int) -> str:
    """Map one verdict onto a SARIF result level.

    The gap to the pass level sets the severity. A target two levels short is a real
    failure. A target one level short is close, and a reviewer reads it differently.

    :param verdict: The council verdict.
    :param pass_level: The rubric level that counts as a pass.
    :returns: ``"none"``, ``"note"``, ``"warning"``, or ``"error"``.
    """
    if verdict.status is not ComplianceStatus.FAIL:
        return "none"
    gap = pass_level - verdict.level
    if gap >= _ERROR_GAP:
        return "error"
    if gap >= 1:
        return "warning"
    return "note"


def location_for(citation: Citation) -> dict[str, Any]:
    """Build one SARIF location from one citation.

    :param citation: The quoted evidence.
    :returns: The location object.
    """
    physical: dict[str, Any] = {"artifactLocation": {"uri": citation.path}}
    if citation.line is not None:
        region: dict[str, Any] = {"startLine": citation.line}
        if citation.quote:
            region["snippet"] = {"text": citation.quote}
        physical["region"] = region
    return {"physicalLocation": physical}


def rule_for(target: Target) -> dict[str, Any]:
    """Build the SARIF rule that describes one target.

    :param target: The target.
    :returns: The ``reportingDescriptor`` object.
    """
    rule: dict[str, Any] = {
        "id": target.id,
        "name": rule_name(target.id),
        "shortDescription": {"text": target.title},
        "fullDescription": {"text": target.description},
        "defaultConfiguration": {"level": default_level(target)},
        "help": {"text": target.rubric_text()},
        "properties": {
            "tags": list(target.tags),
            "maturity": target.maturity,
            "targetStatus": str(target.status),
        },
    }
    if target.edition is not None:
        rule["properties"]["edition"] = target.edition
    if target.references:
        rule["helpUri"] = target.references[0]
    if target.body:
        rule["help"]["markdown"] = target.body
    return rule


def result_for(
    verdict: Verdict,
    *,
    rule_index: int,
    pass_level: int,
) -> dict[str, Any]:
    """Build the SARIF result that reports one verdict.

    :param verdict: The council verdict.
    :param rule_index: Where the matching rule sits in ``tool.driver.rules``.
    :param pass_level: The rubric level that counts as a pass.
    :returns: The result object.
    """
    passing = verdict.status is not ComplianceStatus.FAIL
    result: dict[str, Any] = {
        "ruleId": verdict.target_id,
        "ruleIndex": rule_index,
        "kind": "pass" if passing else "fail",
        "level": result_level(verdict, pass_level),
        "message": {"text": _message(verdict, pass_level)},
        "locations": [location_for(citation) for citation in verdict.citations],
        "properties": {
            "level": verdict.level,
            "score": verdict.council_score,
            "status": str(verdict.status),
            "direction": str(verdict.direction),
            "cached": verdict.cached,
            "councilId": verdict.council_id,
            "spreadRoundOne": verdict.spread_r1,
            "spreadFinal": verdict.spread_final,
            "recommendations": list(verdict.recommendations),
        },
    }
    if verdict.evidence_hash:
        result["partialFingerprints"] = {"sodbreakEvidenceHash/v1": verdict.evidence_hash}
    if verdict.exemption is not None:
        result["suppressions"] = [
            {
                "kind": "external",
                "justification": verdict.exemption.reason,
                "properties": {"approvedBy": verdict.exemption.approved_by},
            }
        ]
    return result


def _message(verdict: Verdict, pass_level: int) -> str:
    """Write the one line a reviewer reads first.

    :param verdict: The council verdict.
    :param pass_level: The rubric level that counts as a pass.
    :returns: The message text.
    """
    head = (
        f"{verdict.target_id} sits at rubric level {verdict.level} of {MAX_LEVEL}. "
        f"A pass needs level {pass_level}."
    )
    if verdict.status is ComplianceStatus.EXEMPT:
        head = f"{verdict.target_id} is exempt at rubric level {verdict.level} of {MAX_LEVEL}."
    reason = verdict.reason.strip()
    return f"{head} {reason}" if reason else head


def sarif_log(
    verdicts: Sequence[Verdict],
    *,
    targets: Iterable[Target],
    pass_level: int,
    cycle_id: str = "",
    repository_uri: str = "",
    revision: str = "",
) -> dict[str, Any]:
    """Build the whole SARIF document for one cycle.

    Only the targets the verdicts name become rules. A rule nobody reported would read as
    a control that passed, and a target that never ran is a different thing.

    :param verdicts: The verdicts to report, in the order they appear.
    :param targets: The target library the verdicts came from.
    :param pass_level: The rubric level that counts as a pass.
    :param cycle_id: The cycle the verdicts came from. It becomes the automation id, which
        GitHub reads as the category, so two cycles do not overwrite each other.
    :param repository_uri: The repository the scan ran against.
    :param revision: The commit the scan ran against.
    :returns: The document, ready for :func:`json.dumps`.
    """
    by_id = {target.id: target for target in targets}
    reported = [verdict for verdict in verdicts if verdict.target_id in by_id]
    order: list[str] = []
    for verdict in reported:
        if verdict.target_id not in order:
            order.append(verdict.target_id)
    rules = [rule_for(by_id[target_id]) for target_id in order]
    index_of = {target_id: index for index, target_id in enumerate(order)}
    results = [
        result_for(verdict, rule_index=index_of[verdict.target_id], pass_level=pass_level)
        for verdict in reported
    ]
    run: dict[str, Any] = {
        "tool": {
            "driver": {
                "name": TOOL_NAME,
                "version": __version__,
                "informationUri": INFORMATION_URI,
                "rules": rules,
            }
        },
        "results": results,
        "invocations": [
            {
                "executionSuccessful": True,
                "endTimeUtc": _stamp(),
                "properties": {"passLevel": pass_level},
            }
        ],
    }
    if cycle_id:
        run["automationDetails"] = {"id": f"{TOOL_NAME}/{cycle_id}"}
    if repository_uri:
        provenance: dict[str, Any] = {"repositoryUri": repository_uri}
        if revision:
            provenance["revisionId"] = revision
        run["versionControlProvenance"] = [provenance]
    return {"$schema": SARIF_SCHEMA, "version": SARIF_VERSION, "runs": [run]}


def _stamp() -> str:
    """Return the current time in the format SARIF requires.

    SARIF asks for a UTC timestamp ending in ``Z``. ``datetime.isoformat`` writes
    ``+00:00`` instead, so this replaces the offset.

    :returns: The timestamp.
    """
    now = dt.datetime.now(tz=dt.UTC).replace(microsecond=0)
    return now.isoformat().replace("+00:00", "Z")

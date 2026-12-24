"""The target pages.

A target is a markdown policy file, and the library loads at startup. So the list page
reads the registry rather than the store. The detail page adds the latest verdict, which
the loop writes into the project partition.

The detail page renders the markdown body as plain text inside a block rather than as HTML.
A target file is trusted content today, but a later phase may load a target from a
repository under development, and that content is not trusted.
"""

from __future__ import annotations

from flask import Blueprint, abort, render_template, request

from sodbreak.web.context import context

__all__ = ["bp"]

bp = Blueprint("targets", __name__, url_prefix="/targets")


@bp.route("/")
def index() -> str:
    """List the targets.

    A ``tag`` or ``maturity`` query value filters the list. The filter links on the page
    carry them, so a person needs no form.

    :returns: The page.
    """
    ctx = context()
    registry = ctx.registry
    maturity = request.args.get("maturity", type=int)
    found = registry.active(maturity) if maturity is not None else list(registry)
    tag = request.args.get("tag")
    if tag:
        # Match on the id. A Target is a pydantic model, and pydantic models are not
        # hashable, so a set of targets would raise rather than filter.
        wanted = {target.id for target in registry.by_tag(tag)}
        found = [target for target in found if target.id in wanted]
    latest = {verdict.target_id: verdict for verdict in ctx.reader.target_verdicts()}
    return render_template(
        "targets/index.html",
        targets=sorted(found, key=lambda target: target.id),
        verdicts=latest,
        tags=registry.tags(),
        maturity=maturity,
        tag=tag,
        state=ctx.reader.project(),
        pass_level=ctx.reader.pass_level,
    )


@bp.route("/<target_id>")
def detail(target_id: str) -> str:
    """Render one target with its rubric, its evidence rules, and its latest verdict.

    :param target_id: The target id.
    :returns: The page.
    """
    ctx = context()
    if target_id not in ctx.registry:
        abort(404)
    verdict = next(
        (found for found in ctx.reader.target_verdicts() if found.target_id == target_id),
        None,
    )
    return render_template(
        "targets/detail.html",
        target=ctx.registry.get(target_id),
        verdict=verdict,
        state=ctx.reader.project(),
    )

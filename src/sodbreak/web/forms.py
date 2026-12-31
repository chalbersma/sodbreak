"""The forms a person submits.

A form carries a CSRF token, which :class:`flask_wtf.CSRFProtect` checks on every post.
That is the reason an answer and a maturity decision arrive through a form rather than
through the API. An API client cannot carry the token, and an answer releases a blocked
cycle, so the write deserves a confirm step.

A requeue has a form too, and it also has an API route. The API route needs an explicit
CSRF exemption, which :func:`~sodbreak.web.api.register_api` grants. The write is small and
it is reversible, so the exemption is defensible where one for the maturity decision would
not be. ``possible_todo.md`` records the authentication work that exemption still needs.

:var MAX_ANSWER: How long a free text answer may be.
"""

from __future__ import annotations

from flask_wtf import FlaskForm
from wtforms import (
    BooleanField,
    HiddenField,
    IntegerField,
    PasswordField,
    SelectField,
    StringField,
    SubmitField,
    TextAreaField,
)
from wtforms.fields.choices import SelectChoice
from wtforms.validators import DataRequired, Length, NumberRange, Optional

from sodbreak.loop.continuations import MAX_MESSAGE
from sodbreak.models.cycle import AskKind
from sodbreak.models.score import MAX_MATURITY, MIN_MATURITY
from sodbreak.web.writer import TOKEN_MULTIPLIERS

__all__ = [
    "ASK_KIND_LABELS",
    "MAX_ANSWER",
    "MAX_TOKEN_NAME",
    "AnswerForm",
    "BudgetOverrideForm",
    "CloseSessionsForm",
    "EnsureUserForm",
    "LogoutForm",
    "MaturityGoalForm",
    "MemberForm",
    "ModelOverrideForm",
    "NewProjectForm",
    "ProjectForm",
    "ProposalForm",
    "QueuePauseForm",
    "RejectForm",
    "ReleaseWaitForm",
    "RemoveKeyForm",
    "RequestTicketForm",
    "RequeueForm",
    "RevokeMemberForm",
    "RevokeTokenForm",
    "SayForm",
    "ScoreAllForm",
    "ScoreTargetForm",
    "SecretForm",
    "SecretNameForm",
    "StartNowForm",
    "TargetIdForm",
    "TargetOverrideForm",
    "TokenForm",
    "UserIdForm",
]

#: How long a free text answer may be.
MAX_ANSWER = 2000

#: How long the name of an API token may be.
MAX_TOKEN_NAME = 60


class NewProjectForm(FlaskForm):
    """Create one project, as an admin.

    The id is the slug every key and every URL carries, so it cannot change afterwards. The
    rest is set on the project's own settings page.
    """

    project_id = StringField(
        "Id",
        validators=[DataRequired(), Length(max=60)],
        description="Lower case words joined by hyphens. It cannot change afterwards.",
    )
    name = StringField(
        "Name",
        validators=[Length(max=80)],
        description="What a page calls it. Empty shows the id.",
    )
    owner = StringField(
        "First owner",
        validators=[Length(max=120)],
        description="An email address. Empty makes you the owner.",
    )
    create = SubmitField("Create the project")


class ProjectForm(FlaskForm):
    """Edit the configuration of one project.

    Every field maps onto one key of :class:`~sodbreak.models.project.ProjectConfig`, and the
    view builds the record from them, so the settings validators run on the result. A refused
    value comes back as one sentence on the page.
    """

    name = StringField("Name", validators=[Length(max=80)])
    jira_url = StringField("Jira site", validators=[Length(max=200)])
    jira_project_key = StringField("Jira project key", validators=[Length(max=40)])
    jira_epic = StringField("Jira epic", validators=[Length(max=40)])
    jira_framework_type = StringField("Framework issue type", validators=[Length(max=60)])
    jira_cloud = SelectField(
        "Jira product",
        choices=[
            SelectChoice(value="", label="derive from the site"),
            SelectChoice(value="true", label="Cloud"),
            SelectChoice(value="false", label="Data Center"),
        ],
        default="",
    )
    forge_kind = SelectField(
        "Forge",
        choices=[
            SelectChoice(value="github", label="GitHub"),
            SelectChoice(value="bitbucket", label="Bitbucket"),
        ],
        default="github",
    )
    forge_base_url = StringField("Forge API root", validators=[Length(max=200)])
    forge_org = StringField("Organization", validators=[Length(max=120)])
    forge_repo = StringField("Repository", validators=[Length(max=120)])
    forge_repo_url = StringField("Clone URL", validators=[Length(max=300)])
    forge_default_branch = StringField("Default branch", validators=[Length(max=120)])
    forge_branch_prefix = StringField("Branch prefix", validators=[Length(max=60)])
    pass_level = IntegerField("Pass level", validators=[NumberRange(min=1, max=5)])
    promote_quorum = StringField("Promotion quorum", validators=[Length(max=10)])
    promote_cycles = IntegerField("Promotion cycles", validators=[NumberRange(min=1)])
    promote_blocking_fail = IntegerField("Blocking failures", validators=[NumberRange(min=0)])
    promote_confirm = BooleanField("A person confirms a maturity change")
    demote_cycles = IntegerField("Demotion cycles", validators=[NumberRange(min=1)])
    save = SubmitField("Save the project")


class MemberForm(FlaskForm):
    """Grant one user a role in the project."""

    user_id = StringField(
        "User",
        validators=[DataRequired(), Length(max=120)],
        description="An email address, or svc: and a slug for a service principal.",
    )
    role = SelectField(
        "Role",
        choices=[
            SelectChoice(value="watcher", label="watcher: reads"),
            SelectChoice(value="actor", label="actor: runs things"),
            SelectChoice(value="owner", label="owner: configures the project"),
        ],
        default="watcher",
    )
    grant = SubmitField("Grant")


class RevokeMemberForm(FlaskForm):
    """Remove one user from the project."""

    user_id = HiddenField(validators=[DataRequired()])
    revoke = SubmitField("Revoke")


class TargetOverrideForm(FlaskForm):
    """Add or replace one target for the project, as markdown with frontmatter."""

    source = TextAreaField(
        "Target file",
        validators=[DataRequired(), Length(max=60_000)],
        description="The whole file: the frontmatter block and the markdown body.",
    )
    save = SubmitField("Save the target")


class TargetIdForm(FlaskForm):
    """Name one target, for a removal or a disable."""

    target_id = HiddenField(validators=[DataRequired()])
    apply = SubmitField("Apply")


class ModelOverrideForm(FlaskForm):
    """Point one council role at a model for this project alone."""

    role = StringField(
        "Role",
        validators=[DataRequired(), Length(max=60)],
        description="A key from the [models] table, such as actor or councilor.fast.",
    )
    model = StringField(
        "Model",
        validators=[DataRequired(), Length(max=120)],
        description="A pydantic-ai model string, such as anthropic:claude-sonnet-5.",
    )
    save = SubmitField("Set the model")


class RemoveKeyForm(FlaskForm):
    """Remove one overlay entry, named by its key."""

    key = HiddenField(validators=[DataRequired()])
    remove = SubmitField("Remove")


class BudgetOverrideForm(FlaskForm):
    """Change one budget ceiling for this project alone."""

    key = StringField(
        "Budget field",
        validators=[DataRequired(), Length(max=60)],
        description="A field of the [budget] table, such as max_cycle_usd.",
    )
    value = StringField(
        "Value",
        validators=[DataRequired(), Length(max=40)],
        description="A number.",
    )
    save = SubmitField("Set the ceiling")


class MaxJobsForm(FlaskForm):
    """Set how many ephemeral worker Jobs the dispatcher may run for one project at once.

    A platform admin's field. A Job is cluster capacity every project shares, so an owner
    raising it would take slots from the others. An empty value clears the override and the
    project reads ``dispatch.max_jobs_per_project`` again.
    """

    max_jobs = IntegerField(
        "Jobs at once",
        validators=[Optional(), NumberRange(min=1, max=64)],
        description="Leave empty to read the platform default.",
    )
    save = SubmitField("Set the jobs cap")


class SummaryForm(FlaskForm):
    """Ask the worker to post the weekly Jira comment for one week again.

    The choices are the weeks the store holds for the issue plus the current one, and the
    view fills them, so the form itself validates no choice. The worker reads the week off
    the ask message and treats anything unshaped as the current week.
    """

    week = SelectField(
        "Week",
        validate_choice=False,
        description="The ISO week to post. The current week is first.",
    )
    post = SubmitField("Post the weekly summary")


class ForgeTokenForm(FlaskForm):
    """Set the repository token for this project alone.

    The name is fixed by ``forge.kind`` on the server, so an owner pastes a value and never
    has to know that the secret is called ``GITHUB_TOKEN`` or ``BITBUCKET_TOKEN``.
    """

    value = PasswordField(
        "Repository token",
        validators=[DataRequired()],
        description=(
            "A token scoped to this repository: a GitHub fine grained token with contents "
            "and pull requests write, a Bitbucket repository access token, or a Data Center "
            "HTTP access token. It carries git over HTTPS and the pull request API."
        ),
    )
    save = SubmitField("Set the repository token")


class DeployKeyForm(FlaskForm):
    """Set the SSH deploy key for this project alone."""

    value = TextAreaField(
        "Deploy key",
        validators=[DataRequired()],
        render_kw={"rows": 6, "cols": 72, "spellcheck": "false"},
        description=(
            "The private key, as the PEM text, with write access on the repository. It "
            "carries git over SSH alone. The pull request API still uses a token."
        ),
    )
    save = SubmitField("Set the deploy key")


class KnownHostsForm(FlaskForm):
    """Set the SSH host keys of a self hosted forge for this project alone."""

    value = TextAreaField(
        "Known hosts",
        validators=[DataRequired()],
        render_kw={"rows": 3, "cols": 72, "spellcheck": "false"},
        description=(
            "known_hosts lines for the forge host, as ssh-keyscan prints them. github.com "
            "and bitbucket.org ship with sodbreak and need none."
        ),
    )
    save = SubmitField("Set the known hosts")


class ForgeCheckForm(FlaskForm):
    """Prove the project's credentials reach the repository."""

    check = SubmitField("Check access")


class SecretForm(FlaskForm):
    """Set one project secret. The value is never shown again."""

    name = StringField(
        "Name",
        validators=[DataRequired(), Length(max=80)],
        description=(
            "Upper case, like a variable. JIRA_TOKEN, GITHUB_TOKEN, and BITBUCKET_TOKEN "
            "replace the global credential for this project."
        ),
    )
    value = PasswordField(
        "Value",
        validators=[DataRequired(), Length(max=4000)],
        description="Stored encrypted. Nobody reads it back.",
    )
    kind = SelectField(
        "Kind",
        choices=[
            SelectChoice(value="credential", label="credential: Jira or forge"),
            SelectChoice(value="api_key", label="api_key: a model provider"),
            SelectChoice(value="other", label="other"),
        ],
        default="other",
    )
    expose_to_sandbox = BooleanField(
        "Reach the Act sandbox as an environment variable",
        description="Leave this off for a credential the host side uses.",
    )
    use_cycle = BooleanField(
        "Act cycles",
        default=True,
        description="The Act stage, its repair pass, a requested turn, and a rebase.",
    )
    use_ops = BooleanField("Ops errands", default=True, description="An sb:ops run.")
    use_planning = BooleanField(
        "Report and ticket errands",
        default=True,
        description="An sb:report or sb:ticket run, and the report and tickets asks.",
    )
    note = StringField("Note", validators=[Length(max=200)])
    save = SubmitField("Set the secret")

    def uses(self) -> list[str]:
        """Return the run kinds the boxes name.

        :returns: The ``SecretUse`` values ticked, in enum order.
        """
        from sodbreak.models.project import SecretUse

        ticked = {
            SecretUse.CYCLE: self.use_cycle.data,
            SecretUse.OPS: self.use_ops.data,
            SecretUse.PLANNING: self.use_planning.data,
        }
        return [use.value for use, on in ticked.items() if on]


class SecretNameForm(FlaskForm):
    """Name one secret, for a removal."""

    name = HiddenField(validators=[DataRequired()])
    delete = SubmitField("Delete")


class UserIdForm(FlaskForm):
    """Name one user, for an admin action on the platform settings page."""

    user_id = HiddenField(validators=[DataRequired()])
    apply = SubmitField("Apply")


class EnsureUserForm(FlaskForm):
    """Create one user record ahead of their first login, as an admin."""

    user_id = StringField(
        "User",
        validators=[DataRequired(), Length(max=120)],
        description="An email address, or svc: and a slug for a service principal.",
    )
    create = SubmitField("Add the user")


class LogoutForm(FlaskForm):
    """End the browser session.

    A logout is a post rather than a link, so a cross site image tag cannot log a person out.
    One submit field and nothing to edit.
    """

    logout = SubmitField("Sign out")


class TokenForm(FlaskForm):
    """Mint one API token.

    The name is what the person calls it on the profile page, such as ``laptop`` or ``ci``.
    The days bound its life. The view caps the days at ``auth.token_max_days``, because the
    form cannot read the settings.
    """

    name = StringField(
        "Name",
        validators=[DataRequired(), Length(max=MAX_TOKEN_NAME)],
        description="What you will call this token when you read the list.",
    )
    days = IntegerField(
        "Days",
        validators=[DataRequired(), NumberRange(min=1)],
        default=30,
        description="How long it works. The configured maximum caps it.",
    )
    mint = SubmitField("Mint a token")


class RevokeTokenForm(FlaskForm):
    """Revoke one API token.

    The route reads the token id from the path, so the form names no token. One submit field
    and nothing to edit.
    """

    revoke = SubmitField("Revoke")


class CloseSessionsForm(FlaskForm):
    """Close every browser session this user holds, this one included.

    A person who lost a laptop presses this. One submit field and nothing to edit.
    """

    close = SubmitField("Sign out everywhere")


class AnswerForm(FlaskForm):
    """Answer one open question.

    One field covers both question shapes. A question with options renders a select, and a
    question with none renders a text box. Both post the same field name, and
    :meth:`~sodbreak.jira.feedback.FeedbackChannel.answer` refuses an answer that is not
    one of the offered options. So the option check stays in one place rather than in the
    form and the channel both.
    """

    answer = StringField(
        "Answer",
        validators=[DataRequired(), Length(max=MAX_ANSWER)],
        description="What the loop should do. An option question accepts only its options.",
    )
    submit = SubmitField("Answer")


class ProposalForm(FlaskForm):
    """Confirm or refuse the open maturity proposal.

    Two submit fields rather than one hidden decision field. The pressed button names the
    decision, so a replayed post cannot turn a refusal into a promotion.
    """

    confirm = SubmitField("Confirm the change")
    reject = SubmitField("Leave the maturity alone")


class QueuePauseForm(FlaskForm):
    """Hold every new pickup, or let them resume.

    Two submit fields rather than one checkbox, for the reason :class:`ProposalForm` gives.
    The pressed button names the decision, so a replayed post cannot resume a queue somebody
    paused on purpose.

    The page renders one button at a time, because the queue is either held or it is not.
    Both fields exist on the class so the view can read which one arrived.

    Two pages carry this form, so it names the one to come back to. The field holds a key
    rather than a URL, and
    :data:`~sodbreak.web.views.dashboard.RETURN_PAGES` maps the key to an endpoint. A field a
    person can edit must not decide where a redirect lands, and an unknown key returns to the
    dashboard rather than refusing, because the write already happened by then.
    """

    pause = SubmitField("Pause the queue")
    resume = SubmitField("Resume the queue")
    back = HiddenField(default="dashboard")


#: The ask kinds a form offers, with the label a person reads. The order is the order the
#: select shows, and the first one is the default because it is what the form always did.
ASK_KIND_LABELS: tuple[tuple[AskKind, str], ...] = (
    (AskKind.TURN, "Another Act turn, editing the branch"),
    (AskKind.PR, "Finish the work and deliver a pull request"),
    (AskKind.REPORT, "Write a report on this issue"),
    (AskKind.TICKETS, "File Jira issues for this topic"),
    (AskKind.OPS, "Run an ops errand with this application"),
    (AskKind.SUMMARY, "Post the weekly Jira summary again, for the week in the message"),
    (AskKind.REBASE, "Rebase the branch onto the default branch"),
)


class SayForm(FlaskForm):
    """Tell one cycle to run one more Act turn.

    The route reads the cycle id from the path, so the form names no cycle.

    A text area rather than a text box. The message is an instruction to an agent, and a
    person writes more than one line of it. The length bound matches
    :data:`~sodbreak.loop.continuations.MAX_MESSAGE`, so the form and the writer refuse the
    same thing rather than two different things.
    """

    kind = SelectField(
        "What to ask for",
        choices=[SelectChoice(value=kind.value, label=label) for kind, label in ASK_KIND_LABELS],
        default=AskKind.TURN.value,
        description=(
            "A turn edits the branch. A pull request turn finishes the work and delivers "
            "it. A report, tickets, or ops ask runs an errand over this cycle's issue, "
            "narrowed to what you write. A rebase moves the branch onto the default branch."
        ),
    )
    message = TextAreaField(
        "Tell the agent what to do",
        validators=[DataRequired(), Length(max=MAX_MESSAGE)],
        description="One instruction. The agent keeps what it already knows about the work.",
    )
    say = SubmitField("Ask")


class RejectForm(FlaskForm):
    """Reject what one finished cycle delivered, and send the issue back to the queue.

    The route reads the issue key from the path. The cycle id travels in a hidden field,
    because the work page and the cycle page both post this form and the writer refuses a
    cycle that is not the item's latest. A replayed post is harmless, because the writer
    refuses an item that is not done.

    The note is the whole point. The next cycle reads it in the Plan prompt and in the Act
    prompt, so a person writes what went wrong and what to do instead. The length bound
    matches :data:`~sodbreak.loop.continuations.MAX_MESSAGE`, for the reason
    :class:`SayForm` gives.
    """

    cycle_id = HiddenField(validators=[DataRequired()])
    note = TextAreaField(
        "What went wrong, and what to do instead",
        validators=[DataRequired(), Length(max=MAX_MESSAGE)],
        description=(
            "The next cycle reads this. Say what the delivered change got wrong and what a "
            "right change looks like."
        ),
    )
    reject = SubmitField("Reject and run again")


class RequeueForm(FlaskForm):
    """Return one failed work item to the queue.

    The route reads the issue key from the path, so the form names no issue. A replayed post
    is harmless, because :meth:`~sodbreak.web.writer.StoreWriter.requeue` refuses an item
    that is not failed.

    Three fields a person edits.

    The token multiplier
        A run that reached the cycle token ceiling stops mid plan, so a retry under the
        same ceiling reaches the same place. The stage table marks that case, which is how
        a person knows to raise it.

        The choices come from :data:`~sodbreak.web.writer.TOKEN_MULTIPLIERS`, and
        ``coerce`` makes the submitted value a float. A value outside the list fails
        validation, so the writer's own range check covers the API route alone.

    The origin refresh
        A person who fixed the branch by hand and pushed needs the next cycle to start
        from that commit. This box asks for it. It defaults to false, because it discards
        whatever the failed run left uncommitted in the worktree.

    The commit discard
        A cycle can leave a branch worse than it found it, and every later cycle then
        builds on what it left. This box throws the branch away and starts the next cycle
        from the default branch. It defaults to false, and its label warns, because it
        discards every commit the branch holds.

    :meth:`validate` refuses the two boxes together. They ask for opposite moves, so a
    person who ticked both has not decided which they want. The writer refuses the pair
    too, which covers the API route.

    ``SelectChoice`` rather than a plain tuple. wtforms 3.3 deprecated the tuple form, and
    it removes it in 3.4.
    """

    token_multiplier = SelectField(
        "Token ceiling",
        choices=[SelectChoice(value=str(value), label=label) for value, label in TOKEN_MULTIPLIERS],
        coerce=float,
        default=1.0,
        description="Raise the cycle token ceiling for this attempt alone.",
    )
    refresh_from_origin = BooleanField(
        "Grab fresh commits from origin",
        default=False,
        description="Reset the work branch onto the commit origin holds. This discards "
        "uncommitted work in the worktree.",
    )
    discard_commits = BooleanField(
        "Discard every commit on this branch",
        default=False,
        description="Reset the work branch onto the default branch. The push then forces, "
        "and the open pull request shows the new work alone.",
    )
    requeue = SubmitField("Try this issue again")

    def validate(self, extra_validators: dict[str, list[object]] | None = None) -> bool:
        """Check the fields, then refuse the two reset boxes together.

        :param extra_validators: Validators the caller added, which wtforms passes through.
        :returns: True when the form is valid.
        """
        if not super().validate(extra_validators):
            return False
        if self.refresh_from_origin.data and self.discard_commits.data:
            message = (
                "Pick one. The refresh takes what origin holds for this branch, and the "
                "discard throws the branch away and starts from the default branch."
            )
            self.refresh_from_origin.errors = [*self.refresh_from_origin.errors, message]
            self.discard_commits.errors = [*self.discard_commits.errors, message]
            return False
        return True


class StartNowForm(FlaskForm):
    """Start one held work item before its delay elapses.

    The route reads the issue key from the path, so the form names no issue. One submit
    field and nothing to edit, because the decision carries no options.

    A replayed post is harmless, because the flag already reads true and
    :meth:`~sodbreak.web.writer.StoreWriter.start_now` refuses an item that is not queued.
    """

    start = SubmitField("Start this issue now")


class ReleaseWaitForm(FlaskForm):
    """Let one waiting work item run once, despite its ``sb:wait`` label.

    The route reads the issue key from the path, so the form names no issue. One submit
    field and nothing to edit, because the decision carries no options.

    A replayed post is harmless for the same reason :class:`StartNowForm` is. The flag
    already reads true, and :meth:`~sodbreak.web.writer.StoreWriter.release_wait` refuses an
    item that is not queued.
    """

    release = SubmitField("Run this issue once")


class RequestTicketForm(FlaskForm):
    """Ask the worker to file the Jira issue one failing target deserves.

    The route reads the target id from the path, so the form names no target. One submit
    field and nothing to edit, because sodbreak composes the whole issue from the verdict.

    A replayed post is nearly harmless. The record already reads requested, and
    :meth:`~sodbreak.web.writer.StoreWriter.request_ticket` refuses a target whose issue is
    already open. A post that lands twice before the worker polls files one issue, because
    the groom reads the record once per pass.
    """

    request = SubmitField("File this issue")


class ScoreTargetForm(FlaskForm):
    """Ask the worker to score one target.

    The route reads the target id from the path, so the form names no target. One submit
    field and nothing to edit, because the council composition comes from configuration.

    A replayed post costs nothing. One target holds one request, so the second post
    overwrites the first rather than queueing a second council run.
    """

    score = SubmitField("Score this target now")


class ScoreAllForm(FlaskForm):
    """Ask the worker to score every active target.

    A separate class from :class:`ScoreTargetForm`, because the two buttons sit on different
    pages and carry different weight. This one runs one council per active target, so the
    page states how many that is before a person presses it.
    """

    score = SubmitField("Score every active target")


class MaturityGoalForm(FlaskForm):
    """Set the maturity the project aims at.

    A select rather than a number box. The range is 1 to 10 and every value is meaningful, so
    a list shows the whole choice and refuses everything else without a validator.

    This is not :class:`ProposalForm`. That one answers a move the promotion rule proposed.
    This one sets the goal the rule works from, and the rule still moves the number on its
    own afterwards.

    **No default on the field.** wtforms falls back to the default when a post carries no
    value for a select, so a default here would turn a truncated post into a write. The
    write this one does is the widest in the web process, and a silent drop to maturity 1
    would deactivate most of the registry. With no default the field reads ``None``, the
    choice check refuses it, and the route says the form is stale. The view fills the field
    from the stored maturity for the page that renders it.

    ``SelectChoice`` rather than a plain tuple, for the reason :class:`RequeueForm` gives.
    """

    maturity = SelectField(
        "Maturity goal",
        choices=[
            SelectChoice(value=str(level), label=str(level))
            for level in range(MIN_MATURITY, MAX_MATURITY + 1)
        ],
        coerce=int,
        description="Which targets count as active. A higher goal scores more of them.",
    )
    save = SubmitField("Set the goal")

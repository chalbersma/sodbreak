# Concepts

This page is a glossary, and it is binding. One word means one thing across the code, the
documentation, and the log records. A synonym in a log field would break a query, and a
synonym in a prompt would confuse a council.

## The vocabulary

target
: A markdown policy file with YAML frontmatter. The frontmatter carries the metadata and
  the rubric. The body carries the guidance a council reads.

maturity
: An integer from 1 to 10. A target declares the maturity at which it starts to apply. A
  project declares the maturity it currently holds.

active target
: A target whose own maturity value is at or below the project maturity. Only an active
  target gets a council, so an early project scores against few targets.

work item
: One Jira issue the queue claimed, with the lease and the history sodbreak keeps for it.

work kind
: What shape of run one work item asks for. A Jira label decides it. There are four:
  `cycle`, `ops`, `ticket`, and `report`.

cycle
: One pass of Improve, Plan, Act, and Observe. It ends in a pull request. An issue with no
  kind label is a cycle.

errand
: One run that is not a cycle. An errand runs one phase, mounts the repository read only,
  and opens no pull request. The three errand kinds are `ops`, `ticket`, and `report`.

operations ticket
: An issue labelled `sb:ops`. The run uses the application rather than changes it, then
  comments on the issue.

planning ticket
: An issue labelled `sb:ticket` or `sb:report`. The run researches or decides a topic.
  `sb:ticket` files one Jira issue per decision. `sb:report` writes one markdown report.

report
: The markdown one `sb:report` errand wrote. It lives in the blob store, and the issue page
  renders it as plain text.

council
: A set of members that scores one target.

member
: One model with one persona prompt. The model comes from a role name, never from a literal
  model string in code. The persona text comes from the prompt library, never from a literal
  string in code.

prompt library
: The markdown files that hold every council instruction. One directory holds one prompt
  type. A person rewords a prompt without reading Python.

ballot
: One member's rubric level, direction, and rationale for one target.

rubric level
: An integer from 1 to 5, drawn from the target file. Each level names the evidence that
  justifies it.

direction
: One of `better`, `same`, or `worse`, judged against the previous verdict.

control member
: One member that votes in round one and then skips the discussion. Its final ballot shows
  what the discussion did, at no extra model calls.

president
: The elected member that writes the final rationale and the recommendations.

verdict
: The council's recorded score, status, rationale, and recommendations for one target.

dissent
: A ballot that the verdict did not adopt. Every dissent goes to the log.

scorecard
: Every verdict from one stage of one cycle.

meta council
: The single council that writes the next plan. There is one per cycle, not one per target.

evidence pack
: The files, the search hits, and the command output that a council reads. One pack serves
  a whole council, and it is content addressed.

evidence hash
: The content address of one evidence pack. SARIF publishes it as a fingerprint, so a tool
  outside this project reads it.

cache key
: What the verdict cache compares. It covers the evidence, the prompt library, the model
  behind each seat, and the council shape. A matching key lets the engine reuse the last
  verdict instead of re-deciding nothing.

workspace
: One git worktree for one Jira issue, cut from a bare mirror. A cycle mounts it read write.
  An errand mounts it read only.

score request
: One council run a person asked for from the targets page. The web process writes the
  record. A worker claims it on an idle poll.

forge
: GitHub or Bitbucket.

user
: A person or a service principal the platform knows. A person's id is the lower cased email
  the OIDC provider reported. A service principal's id starts with `svc:`.

principal
: Who a request is, once the gate resolved it: the user, how they authenticated, and the role
  they hold in every enabled project.

role
: What a user may do inside one project. `watcher` reads, `actor` runs things, `owner`
  configures the project. A platform admin holds every role everywhere.

ACL
: The map from user id to role that one project record carries.

session
: What a login opens and a logout closes. A page authenticates by its cookie alone.

API token
: A JWT sodbreak minted for one user, or one an accepted external issuer signed. An API path
  authenticates by its bearer header alone.

issuer
: An OIDC provider. `auth.issuer` is the one people log in through. `[auth.issuers]` names
  the external ones whose tokens the API accepts.

project
: One Jira queue, one repository, one maturity rule, and one set of members and overrides.
  One deployment serves several, and one worker polls them all.

project secret
: An encrypted value one project owns. An owner sets it, nobody reads it back, and a run
  reads it in place of the global credential or inside the Act sandbox.

target override
: A target a project supplies or replaces, as markdown with frontmatter, laid over the
  shipped library for that project alone.

ask
: What a person asked one cycle for. A `turn`, a `pr`, a `report`, `tickets`, `ops`, or a
  `rebase`. The worker runs it on its next poll.

rejection
: A person sent a delivered cycle back with a note. The issue returns to the queue, the
  branch resets onto the default branch, and the next cycle reads the note.

rebase
: An ask that moves a finished work branch onto the default branch, resolves what conflicts
  with a model, and pushes with a lease.

## The `sb:` labels

Every label below goes on a Jira issue, and the Jira board stays the control surface. A
person changes what sodbreak does with an issue by editing its labels.

| Label | What it does |
| --- | --- |
| `sb:ops` | Run this issue as an operations errand. |
| `sb:ticket` | Research a topic, then file one Jira issue per decision. |
| `sb:report` | Research a topic, then write one markdown report. |
| `sb:wait` | Hold this issue out of the queue until a person releases it. |

An issue that carries two kind labels takes the first match in the order above. `sb:ops`
wins, because it is the one kind that may reach something outside the repository.

`sb:wait` is not a kind. It applies to every kind, and the chosen runner still decides what
the run does once a person releases it.

## Why a ballot asks for a level and not a number

A ballot does not ask a model for a score from 0 to 100. Models calibrate absolute scales
badly. They cluster in a narrow band, and a small code change moves the number more than the
change deserves. A noisy primary measure would sink the experiment, because then every
council comparison measures noise.

So a ballot carries two judgments, and both are easier than a number.

1. A rubric level, drawn from the target file. Each target defines five anchored levels, and
   each anchor names the evidence that justifies it.
2. A direction, judged against the previous verdict.

A 0 to 100 score still exists, because a dashboard and a promotion rule want one number. It
is derived from the level rather than asked for. Level one maps to 0. Level five maps to 100.

## Why the recorded score is the median

A president is one sample. Letting one member set the number throws away the other ballots
and adds variance for nothing. So the recorded `council_score` is the median of the final
round ballots.

The president still writes the rationale and the recommendations, which is the thing a
president is genuinely good at. The `president_score` sits beside the median as a separate
field. The sweep tool then measures both aggregators against the golden set, so data settles
which one a project should use.

## Why disagreement is measured before the discussion

Discussion makes models agree. Agreement is not accuracy. A council that talks itself into
confident consensus produces a low spread and a wrong answer, which is the worst combination,
because the low spread hides the problem.

So the primary disagreement signal is the round one spread, taken before any member sees
another ballot. The post-discussion spread goes to the record too, as a separate field. A
large gap between them means the discussion moved people a long way, and that deserves a
human look.

## The council protocol

```{plantuml} diags/council-protocol.puml
```

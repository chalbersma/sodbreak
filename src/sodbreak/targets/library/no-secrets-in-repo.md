---
id: no-secrets-in-repo
title: No secrets in the repository
status: Enforced
description: No credential sits in a tracked file. A secret arrives from the environment,
  and a scanner blocks a commit that would add one.
maturity: 1
tags: [security, secrets, hygiene]
references:
  - https://github.com/gitleaks/gitleaks
  - https://direnv.net/
evidence:
  globs: ["**/*", ".gitignore", ".pre-commit-config.yaml", ".gitleaks.toml",
    ".envrc.example"]
  # "-----BEGIN" catches every PEM key header in one pattern. Do not spell a header out
  # here. The detect-private-key hook reads this file too, and it would block the commit.
  greps: ["AKIA", "-----BEGIN", "api_key", "password =",
    "token =", "secret =", "gitleaks", ".envrc"]
  commands: []
rubric:
  1: A credential sits in a tracked file. Anyone with read access holds a working key.
  2: No credential sits in the tree today, and nothing stops the next one. No ignore rule
    and no scanner exist.
  3: Secrets come from the environment, and .gitignore lists the local secret file. No
    scanner runs, so a commit can still add one.
  4: Secrets come from the environment, the local secret file is ignored, a documented
    example file names every variable with no value, and a scanner runs before every commit.
  5: Level 4 holds, and the history is clean. A scan covers the full history, and the
    scanner failure case is tested rather than assumed.
---

## Intent

This target sits at maturity 1, because a leaked credential is the cheapest serious incident
available and the control costs one configuration file.

Four pieces make the control complete.

1. **An ignore rule.** The local secret file, which is `.envrc` under the direnv convention,
   is listed in `.gitignore`.
2. **An example file.** `.envrc.example` names every variable and holds no value. A new
   developer then knows what to set without guessing.
3. **A scanner.** gitleaks runs as a pre-commit hook. The hook blocks the commit rather than
   reporting after the fact.
4. **Environment reading only.** The application reads a secret from the environment. No
   code opens the secret file, because a code path that reads it invites a path that commits
   it.

A clean tree with no scanner is level 2, not level 4. The control is the gate, not the
current state.

## Evidence a council should look for

- Any high entropy string, private key block, or cloud access key id in a tracked file.
- `.gitignore`, and whether it lists the local secret file.
- An example or template file for the environment, and whether its values are empty.
- A pre-commit configuration, and whether a secret scanner is in it.
- Whether any code reads the secret file directly rather than reading the environment.
- A test fixture carrying a realistic looking credential, which trips a scanner and teaches
  a bad habit.

## How to pick a level

Scan the tree first. A real credential is a level 1 finding, and no other evidence changes
that.

Then read the pre-commit configuration. The presence of a scanner hook is the step from
level 3 to level 4. Quote the hook.

Level 5 needs the history scanned, not only the working tree. A secret removed in a later
commit is still live in the history, and a reader of the clone still has it.

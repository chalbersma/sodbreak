"""The projects one deployment runs, and what each one owns.

One record store holds several projects. Each one has its own Jira queue, repository,
maturity rule, members, targets, model overlays, and secrets. This package reads and writes
those records, and it turns one into the :class:`~sodbreak.config.Settings` object every
other layer already takes.

:mod:`sodbreak.projects.catalog`
    The :class:`~sodbreak.projects.catalog.ProjectCatalog`. It lists, creates, updates, and
    seeds projects, builds the per project settings and target registry, and hands out a
    secret store per project.
:mod:`sodbreak.projects.secrets`
    The :class:`~sodbreak.projects.secrets.SecretStore`. One Fernet key encrypts every
    value, and the plain value lives in memory for the length of a call that needs it.
"""

from __future__ import annotations

---
id: zen-one-way
title: One obvious way to do it
status: Enforced
description: One concern has one implementation. A second path to the same outcome exists
  only with a stated reason.
maturity: 2
tags: [style, structure, pep20]
references:
  - https://peps.python.org/pep-0020/
evidence:
  globs: ["src/**/*.py"]
  greps: ["def ", "class ", "Protocol", "import"]
  commands: []
rubric:
  1: Several modules solve the same problem in different ways. A caller has to know which
    one to use.
  2: Duplicate implementations exist, and no module is marked as the one to use.
  3: One path is the main one, and an older path still works. Nothing says which is which.
  4: One concern has one implementation. A deliberate second path, such as a backend behind
    a protocol, carries a docstring saying why it exists.
  5: Level 4 holds, and a shared contract test runs against every implementation of a
    protocol. A new backend cannot drift from the one path.
---

## Intent

"There should be one, and preferably only one, obvious way to do it" is about the caller. Two
ways to do one thing doubles what a caller has to learn and halves the chance that a fix
reaches both.

The line does not forbid an abstraction with several implementations. A storage protocol with
a memory backend and a cloud backend is still one way, because the caller sees one interface.

The failure it names is the undeclared duplicate. Two helper functions that build the same
key. Two modules that both talk to the same API. A reader cannot tell which one is current,
so both stay forever.

## Evidence a council should look for

- Two functions that produce the same value from the same input.
- Two modules that reach the same external service.
- A protocol with several implementations, and whether a shared test runs against all of
  them.
- A docstring naming the one way to do a thing, such as "call this rather than the class".

## How to pick a level

Name both halves of each duplicate you find, with file and line. A duplicate behind one
protocol is not a duplicate, so check for the protocol before counting it.

Level 5 needs a shared contract test. A protocol with two implementations and two separate
test files sits at level 4, because the two can drift without a failure.

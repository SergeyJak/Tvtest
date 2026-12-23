# ASUS control center Implementation Plan

> For agentic workers: implement and verify task by task.

**Goal:** Bring the approved mockup to the Tvtest admin with actual values.
**Architecture:** Keep existing admin routes and overview API; compute map and local CPU history from authenticated responses; share visual primitives across routes.
**Tech stack:** Vanilla HTML/CSS/JS, Python unittest, Playwright.
**Spec:** docs/superpowers/specs/2026-12-23-asus-control-center-design.md.

- [x] Add failing rendered regression assertions: source/reserve distinct, stale/unknown after 503, viewers and data identity, CPU chart samples, all nine views and desktop/mobile not overflowing.
- [x] Implement grouped navigation, shared metal shell and real overview topology/resource column, no new requests.
- [x] Test approved design and all existing actions from local authenticated fixtures; inspect screenshots for all nine views at desktop and mobile.
- [ ] Run node --check and python -m unittest discover -s tests, review diff and publish PR only.

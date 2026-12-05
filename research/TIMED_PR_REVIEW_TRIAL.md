# Timed PR review trial

**Run date:** 2026-12-05. **RepoGraph build:** `524b5e39e31bdf81b5d5c7abb736128f83f0880c`.

In this three-PR trial, RepoGraph helped a reviewer find a conditional compatibility regression in Pluggy that the regular reviewer missed. In Zustand and HTTPX, both reviewers found the same substantive issues. The assisted review took longer on two PRs and slightly less time on one. This was a small, exploratory trial of a review workflow.

## Methodology

- **Cases.** Three merged public PRs covering Python and TypeScript. The cases were fixed before the completed run, using the same PRs as the interrupted pilot. The table pins the exact merge base and PR head used for each patch.
- **Reviewers.** Two fresh coding-agent sessions per PR, using the same inherited model configuration and a requested 120-second budget. Each received the same PR description, patch, local source and Git history, and review priorities. The reviews were independent and ran concurrently. Reviewers could search the source and Git history. They did not consult remote PR conversations or run target-project code or tests.
- **Regular review.** The reviewer used Git, source reads, and text search to check behavior, API effects, downstream callers, and gaps in tests.
- **RepoGraph-assisted review.** The reviewer used the same tools and opened a cold `repograph impact --base <merge-base> --markdown` report after reading the patch. They checked the report's leads against the local source.
- **Timing.** Review time is elapsed wall time from the first input read to the saved review. The separate cold RepoGraph time includes process startup, initial indexing, impact analysis, and Markdown rendering. That time is part of the assisted review time. Checkout preparation and adjudication are outside both clocks.
- **Adjudication.** Findings were checked against the pinned source. A miss below means the other reviewer reported an observation that the source supported. Runtime-dependent leads were kept as leads. The six submissions appear in the appendix.

| PR | Merge base | PR head |
|---|---|---|
| [Pluggy #844](https://github.com/pytest-dev/pluggy/pull/844) | `93de545c3a31880feaf0f6bb8870b30d602cf681` | `9d42e9d14edf93cbecdea30b50c89699185ed020` |
| [Zustand #3592](https://github.com/pmndrs/zustand/pull/3592) | `d7a5583cffd80af515f7dfb69583c95cbdc9e2ce` | `d14523f83e9d3277b167279e40e339b899cdeaa7` |
| [HTTPX #482](https://github.com/encode/httpx/pull/482) | `09db6ec935226519b5d4143414209f4478a74a14` | `23438119dce053f111be2f2cb389169d6391e217` |

## Timings

| PR | Regular review | RepoGraph-assisted review | Cold RepoGraph runtime |
|---|---:|---:|---:|
| Pluggy #844 | 30.96 s | 43.29 s | 1.66 s |
| Zustand #3592 | 43.08 s | 47.15 s | 1.14 s |
| HTTPX #482 | 33.53 s | 32.16 s | 0.82 s |

## Findings

### Pluggy #844

Both reviewers traced the normal staticmethod registration fix and found a pre-existing gap in temporary implementations passed to `HookCaller.call_extra`. That path constructs a `HookImpl` without the flag that preserves the first argument of a staticmethod. [Temporary hook path](https://github.com/pytest-dev/pluggy/blob/9d42e9d14edf93cbecdea30b50c89699185ed020/src/pluggy/_caller.py#L229-L250)

The regular reviewer missed a compatibility regression in custom hookspec discovery. The assisted reviewer followed RepoGraph's `_caller.py` lead into the constructor and the documented discovery override. At the base, module hookspecs bypassed static attribute lookup. At the head, a name provided only by a module's `__getattr__` can raise `AttributeError` after a custom discovery override has accepted it. The default discovery path is outside this specific finding. [Base constructor](https://github.com/pytest-dev/pluggy/blob/93de545c3a31880feaf0f6bb8870b30d602cf681/src/pluggy/_decorators.py#L342-L351) · [Head constructor](https://github.com/pytest-dev/pluggy/blob/9d42e9d14edf93cbecdea30b50c89699185ed020/src/pluggy/_decorators.py#L345-L355) · [Discovery override](https://github.com/pytest-dev/pluggy/blob/9d42e9d14edf93cbecdea30b50c89699185ed020/src/pluggy/_manager.py#L381-L399)

### Zustand #3592

Both reviewers verified that persist forwards the third argument to DevTools and still returns the storage write result. Both found that the replacement test uses every existing state key, allowing the test to pass even if replacement is accidentally treated as a merge. The graph led the assisted reviewer to an unchanged middleware type test that already allows the third argument. The regular reviewer reached that test through source search. Neither reviewer established the behavior of action names inferred from the call stack when the caller supplies no label. [Persist wrapper](https://github.com/pmndrs/zustand/blob/d14523f83e9d3277b167279e40e339b899cdeaa7/src/middleware/persist.ts#L221-L234) · [Type test](https://github.com/pmndrs/zustand/blob/d14523f83e9d3277b167279e40e339b899cdeaa7/tests/middlewareTypes.test.tsx#L502-L525) · [Replacement test](https://github.com/pmndrs/zustand/blob/d14523f83e9d3277b167279e40e339b899cdeaa7/tests/devtools.test.tsx#L233-L241)

### HTTPX #482

Both reviewers found that the unchanged public `RequestFiles` type excludes the newly supported `None` filenames and string bodies. They also found that an explicit empty filename now loses its `filename=""` parameter. The graph pointed the assisted reviewer to `httpx/models.py`, where they checked the public type alias and request encoding path. The regular reviewer found the same issues through source search and also caught two documentation inconsistencies that the assisted reviewer missed. [Public upload type](https://github.com/encode/httpx/blob/23438119dce053f111be2f2cb389169d6391e217/httpx/models.py#L84-L93) · [Head filename handling](https://github.com/encode/httpx/blob/23438119dce053f111be2f2cb389169d6391e217/httpx/multipart.py#L67-L74) · [Guide example](https://github.com/encode/httpx/blob/23438119dce053f111be2f2cb389169d6391e217/docs/advanced.md#L305-L324)

## Limits

The trial used one review per workflow per PR and only three PRs. Differences in reviewer choices, concurrent load, and time spent on individual leads can affect the results. The observed times do not establish a speed advantage. The trial checks source evidence, so it cannot establish runtime behavior in cases like stack-based action naming. The findings support testing RepoGraph as a second review pass for cross-file impact.

## Appendix: Reviewer submissions

The submissions are lightly formatted for publication. Links to temporary checkouts use pinned public source URLs here.

### Pluggy #844 · Regular review

**Verified by source inspection**

- No blocking regression found in normal registration. Static lookup returns the descriptor and its function (src/pluggy/_manager.py:100). Registration and hookspec construction preserve that information (src/pluggy/_manager.py:232, src/pluggy/_decorators.py:349), so the leading required `cls` remains in `argnames` and dispatch supplies its value by name (src/pluggy/_execution.py:107). The same branch covers `self`. The added tests cover a registered round trip and discovery from a spec instance (testing/test_pluginmanager.py:217, :239).
- Existing signature checks now apply to this argument. A required implementation `cls` absent from the spec triggers `PluginValidationError` (src/pluggy/_manager.py:454), and a call omitting a required spec `cls` warns (src/pluggy/_caller.py:159).

**Review lead**

- Searching for `HookImpl(` found the documented `HookCaller.call_extra` entry point (docs/index.rst:1014, src/pluggy/_caller.py:250). Passing `Plugin.he_method1` from the new regression test as a temporary implementation still takes the default inference path. Static tracing predicts that dispatch passes only `arg` and raises a missing-positional-argument `TypeError` even if both keywords are supplied (src/pluggy/_decorators.py:314, src/pluggy/_execution.py:107, :147). This predates the patch. If temporary implementations are intended to share the fix, add a focused `call_extra` test using that method.

### Pluggy #844 · RepoGraph-assisted review

#### Verified by static inspection

- **P2 — Custom discovery of dynamic module hookspecs can now fail.** At `src/pluggy/_decorators.py:349`, `HookSpec` calls `inspect.getattr_static` without a default after ordinary lookup succeeds. A module that advertises a hook through `__dir__` and supplies a function through `__getattr__` hits `AttributeError` if a manager override provides its spec options. The base skipped this static lookup for modules. Following the graph's `_caller.py` edge led to the constructor at line 108 and back to the documented override at `_manager.py:391`. Give static lookup a default and test that override with a dynamic module spec.
- Registered static methods preserve the leading required argument. The descriptor survives discovery at `_manager.py:101` and sets the flag at line 237. The restored name participates in registration validation at `_manager.py:455`, missing-argument warnings at `_caller.py:162`, and positional dispatch at `_execution.py:107`. The added integration test exercises a successful call at `testing/test_pluginmanager.py:217`.

#### Review lead

- Searching for `HookImpl(` in the graph-listed dependents found the public `call_extra` path at `_caller.py:250`. Passing an accessed static method `C.extra(cls, arg)` there still drops `cls` because the constructor defaults the flag to false, leaving dispatch one positional value short. This is a pre-existing gap. The existing extras test uses a local function at `testing/test_invocations.py:610`. A static-method case would clarify the intended coverage of this API.

### Zustand #3592 · Regular review

**Verified by static inspection**

- In `devtools(persist(...))`, DevTools installs its setter before invoking persist (`src/middleware/devtools.ts:216,265`). Persist used to pass only state and replace to that captured setter. The patch forwards the entire argument list and still returns the storage write result after updating state (`src/middleware/persist.ts:221–234)). Explicit action names and object payloads now reach DevTools, including its store-prefix path (`src/middleware/devtools.ts:219–242)). No blocking implementation defect found.
- I searched for “no store actions” and middleware composition. The guide's module-level `inc` and `setText` call the bound hook's public setter (`docs/learn/guides/practice-with-no-store-actions.md:26–34`), which React copies from the store API (`src/react.ts:53–58`). An existing composed React-store type test already accepts a third argument (`tests/middlewareTypes.test.tsx:502–525`), so the change closes a runtime gap in an existing typed API.

**Coverage gap and review lead**

- The new tracked-store test checks action strings, payloads, and storage output. Its replacement case supplies every existing key, so dropping `replace: true` would still pass (`tests/devtools.test.tsx:233–241`, `src/vanilla.ts:73–78`). Give the initial state an optional key, omit it in the replacement, and assert its absence in storage and DevTools.
- The guide's example omits the action argument. Following that branch led to stack-based inference (`src/middleware/devtools.ts:174–184,219–225`), which may see persist's wrapper frame instead of the external caller. This is a residual lead for the documented pattern, with engine-specific behavior unverified.

### Zustand #3592 · RepoGraph-assisted review

#### Verified observations

No blocking regression found in static review. With `devtools(persist(...))`, persist now forwards the explicit third argument to the saved DevTools setter. DevTools uses it as the action name or payload and applies the store prefix when configured. Persist still writes the updated state and returns the storage result (`src/middleware/persist.ts:221–233`, `src/middleware/devtools.ts:216–244`).

The graph’s barrel-export edge led to `tests/middlewareTypes.test.tsx:502–525`, which already expects the React bound store’s third argument to type-check in this composition. React copies the vanilla API onto the bound hook (`src/react.ts:53–60`). Searching for the PR’s “No store actions” wording also found the documented module-level `useBoundStore.setState` callers (`docs/learn/guides/practice-with-no-store-actions.md:23–34`).

#### Review leads and test gaps

The guide’s callers omit the action argument. DevTools infers the name from the frame after the first `api.setState` match (`src/middleware/devtools.ts:174–184,219–225`). The persist wrapper already added a frame before this patch, so inference may label the wrapper or fall back to `anonymous`, depending on stack formatting. The new test always supplies an explicit action (`tests/devtools.test.tsx:210–233`). A named external action that omits the label would establish whether the guide’s exact pattern is fixed.

The `replace: true` case supplies every existing key, so its expected state also passes under a merge (`tests/devtools.test.tsx:233–240`). Seed an optional key and omit it from the replacement to detect a dropped flag.

### HTTPX #482 · Regular review

Verified observations

- The documented multipart tuples conflict with the public type annotations. The encoder accepts None filenames and UTF-8-encodes string bodies (httpx/multipart.py:67–81), but both tuple variants in RequestFiles still require a str filename and an IO body (httpx/models.py:84–91). Typed downstream callers can therefore get errors for the new documented inputs. HTTPX ships py.typed (setup.py:49). Searching for multipart_encode and RequestFiles traced both request constructors through encode_data (httpx/models.py:619,696,745) and found the same alias on httpx.post, AsyncClient.post, and Client.post (httpx/api.py:149, httpx/client.py:444,888).
- An explicit empty filename now loses its filename parameter. The base always called _format_param for the filename (base httpx/multipart.py:66), so files={"file": ("", stream, "text/plain")} emitted filename="". The new truthiness check omits it (httpx/multipart.py:69), which can change whether receivers classify the part as an upload. Check for None explicitly if the empty filename should retain its previous wire representation.
- The advanced guide misspells the fallback MIME type and shows "text-content" in the response for an input of "text content" (docs/advanced.md:314,317,324).

Coverage leads

The two new tests exercise the options independently, using ASCII text and calling the encoder directly (tests/test_multipart.py:130,146). Searching for client.post and parse_multipart found an existing client-level parser test at tests/test_multipart.py:77–96. Extend that path with a None filename, non-ASCII text, and explicit text/plain, and assert that the receiver sees the original text as a form field. Add a wire assertion for an empty filename if preserving it. Static review only.

### HTTPX #482 · RepoGraph-assisted review

#### Verified findings

- **[P2] Update the public upload types.** `RequestFiles` still requires `str` filenames and `IO` payloads in both tuple forms. The package ships `py.typed`, so the documented `httpx.post(..., files={"upload-file": (None, "text content", "text/plain")})` call falls outside its published types. Allow `Optional[str]` filenames and `Union[str, IO[...]]` payloads in the tuple forms. [models.py:84](https://github.com/encode/httpx/blob/23438119dce053f111be2f2cb389169d6391e217/httpx/models.py#L84), [api.py:149](https://github.com/encode/httpx/blob/23438119dce053f111be2f2cb389169d6391e217/httpx/api.py#L149), [setup.py:49](https://github.com/encode/httpx/blob/23438119dce053f111be2f2cb389169d6391e217/setup.py#L49)
- **[P2] Preserve explicit empty filenames.** The base renderer emitted `filename=""` for an empty string. The new truthiness check omits the parameter, giving existing empty-name uploads the same disposition as `None` and potentially changing how receivers classify the part. Gate header omission on `self.filename is None`. [multipart.py:69](https://github.com/encode/httpx/blob/23438119dce053f111be2f2cb389169d6391e217/httpx/multipart.py#L69)

#### Caller trace and coverage

RepoGraph pointed to `models.py` as a direct dependent. An `rg` search for `multipart_encode` and `files=files` confirmed that both client request methods forward files through `build_request` to `AsyncRequest`, whose shared encoder calls the changed function. [client.py:336](https://github.com/encode/httpx/blob/23438119dce053f111be2f2cb389169d6391e217/httpx/client.py#L336), [models.py:619](https://github.com/encode/httpx/blob/23438119dce053f111be2f2cb389169d6391e217/httpx/models.py#L619)

The new tests exercise `None` with a stream and a named ASCII string separately. Add a public request-construction case with `None` and non-ASCII text to check omitted filename and UTF-8 bytes together, plus an explicit empty-filename regression case. Receiver classification remains an interoperability lead. [test_multipart.py:130](https://github.com/encode/httpx/blob/23438119dce053f111be2f2cb389169d6391e217/tests/test_multipart.py#L130)

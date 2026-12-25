# The bug taxonomy of the LLM integration layer

4,781 pull requests merged by upstream maintainers, in 755 repositories, each with code changes. Every one is a fix a maintainer accepted, so the sample is what the people who own the code agreed was wrong.

Recurrence is the column that matters. A defect in one code base is a defect. The same defect in thirty code bases is a trap the ecosystem walks into, which makes it worth a lint rule, a benchmark instance or a paragraph of documentation.

## How each fix was classified

From the lines it adds and removes outside tests and docs: the vocabulary of each category is counted and the strongest wins. A fix whose title and changed lines name no provider, model, SDK or wire-format term is classified **Not provider-facing** instead of being forced into a bucket.

Measured on 60 fixes drawn at random and labelled by hand before the classifier saw them (rules were tuned on a separate 30; the 60 were scored once):

| | Correct | 95% interval |
| --- | --- | --- |
| Exact category | 51 of 60 (85%) | 74% to 92% |
| Provider-facing or not | 55 of 60 (92%) | 82% to 96% |

One labeller (me), so the labels carry my judgement and the borderline cases (a finish-reason fix inside a stream, a retry fix in a generic SDK) could go the other way. The sample is too small to say how accurate each category is on its own.

## What the layer is

| Category | Fixes | Repos | Languages | Providers named in the title | Reproduced, of those attempted | Lint rules |
| --- | --- | --- | --- | --- | --- | --- |
| **Provider API compatibility** | 617 | 136 | Go 208, Python 202, TypeScript 85 | Anthropic 164, OpenAI 137, Google 128 | 484 of 533 | LDL001, LDL002, LDL005, LDL008, LDL009, LDL012 |
| **Streaming and tool calls** | 358 | 105 | Go 136, Python 92, TypeScript 50 | OpenAI 93, Anthropic 60, Google 36 | 311 of 338 | LDL010, LDL011 |
| **Token usage and cost** | 240 | 101 | Python 92, Go 58, TypeScript 39 | Google 52, Anthropic 50, OpenAI 39 | 166 of 189 | LDL013, LDL015, LDL016 |
| **Retired model defaults** | 200 | 118 | Python 101, TypeScript 39, Go 33 | Anthropic 80, Google 59, OpenAI 45 | 105 of 126 | LDL007 |
| **RAG and vector stores** | 148 | 47 | Python 72, C# 25, Go 17 | OpenAI 11, Cohere 10, Google 10 | 113 of 132 | - |
| **Errors, retries and limits** | 73 | 44 | Python 30, Go 18, TypeScript 14 | Anthropic 11, OpenAI 10, Google 8 | 61 of 67 | LDL014, LDL017, LDL018 |
| **Parsing and validation** | 44 | 33 | Python 21, Go 13, C# 3 | OpenAI 4, Anthropic 2, Ollama / local 2 | 37 of 39 | LDL003 |
| **Concurrency and async** | 22 | 18 | Python 13, TypeScript 5, Rust 1 | OpenAI 2, Google 1 | 18 of 21 | - |
| **Observability and tracing** | 14 | 10 | Python 10, Go 2, Rust 1 | OpenAI 2, Anthropic 2, Google 1 | 10 of 12 | - |
| **Security** | 14 | 11 | Go 6, Python 5, Rust 1 | OpenAI 2, Anthropic 2, Google 2 | 9 of 10 | - |

1730 of 4,781 fixes (36%) land in the categories above. 2997 (63%) are **Not provider-facing**: they fix ordinary software in repositories that happen to call or wrap an LLM, in 654 repositories. 54 change documentation only.

Two categories are probably under-counted. **Errors, retries and limits** and **Parsing and validation** are small here because a fix that names a provider is drawn to **Provider API compatibility**; of the three hand-labelled errors fixes in the held-out 60, one was classified correctly and two as not provider-facing. Their real size is likely larger, and the counts above should not be read as their size.

## The named patterns

Specific shapes behind the categories, found by matching titles rather than diffs, so these counts are looser than the table above. Each is a mistake made independently by teams who never read each other's code.

| Pattern | Merged fixes | Repos | Rule |
| --- | --- | --- | --- |
| Defaults pointing at retired models | 141 | 86 | LDL007 |
| Unknown or unmapped finish / stop reasons | 104 | 43 | LDL014, LDL018 |
| Cache read and write tokens miscounted | 80 | 52 | LDL016 |
| Reasoning / thinking tokens missing from usage | 43 | 38 | LDL013 |
| Streamed parallel tool calls merged when the provider omits an index | 38 | 34 | LDL010 |
| Sampling parameters sent to Claude models that reject them | 30 | 22 | LDL001, LDL008 |
| Gemini responses with no content or blocked | 20 | 17 | LDL018 |
| Anthropic cumulative message_delta usage | 14 | 13 | LDL015 |
| Tool calls with empty or invalid JSON arguments | 12 | 11 | - *(no rule yet)* |

## What the distribution says

- The layer is not a Python problem. Of the 4,781 fixes, 1453 are in Python repositories, 1229 in Go, 744 in TypeScript, 206 in C# and 197 in Ruby. Tooling that only reads Python misses most of where these bugs live.
- The largest category is Provider API compatibility (617 fixes), followed by Streaming and tool calls (358). Provider API compatibility covers what a model accepts and what the response contains, and is where the classifier is most likely to put a fix that belongs elsewhere.
- Retired model defaults is the one category that is a calendar, not a coding mistake: it recurs on the providers' schedule, which is why the retirement feed exists as a separate project.
- No lint rule covers: RAG and vector stores, Observability and tracing, Concurrency and async, Security. A static model-id check cannot reach them.

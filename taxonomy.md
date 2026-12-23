# The bug taxonomy of the LLM integration layer

4,518 pull requests merged by upstream maintainers, in 735 repositories, each with code changes. Every one is a fix a maintainer accepted, so the sample is what the people who own the code agreed was wrong.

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
| **Provider API compatibility** | 594 | 136 | Go 197, Python 195, TypeScript 82 | Anthropic 160, OpenAI 134, Google 122 | 459 of 507 | LDL001, LDL002, LDL005, LDL008, LDL009, LDL012 |
| **Streaming and tool calls** | 347 | 103 | Go 129, Python 91, TypeScript 48 | OpenAI 91, Anthropic 55, Google 36 | 295 of 323 | LDL010, LDL011 |
| **Token usage and cost** | 226 | 100 | Python 85, Go 55, TypeScript 35 | Google 49, Anthropic 46, OpenAI 39 | 154 of 178 | LDL013, LDL015, LDL016 |
| **Retired model defaults** | 200 | 118 | Python 101, TypeScript 39, Go 33 | Anthropic 80, Google 59, OpenAI 45 | 103 of 126 | LDL007 |
| **RAG and vector stores** | 137 | 46 | Python 67, C# 25, Go 17 | Cohere 10, OpenAI 10, Google 9 | 102 of 121 | - |
| **Errors, retries and limits** | 68 | 43 | Python 26, Go 18, TypeScript 13 | Anthropic 11, OpenAI 10, Google 7 | 57 of 63 | LDL014, LDL017, LDL018 |
| **Parsing and validation** | 41 | 31 | Python 20, Go 12, C# 3 | OpenAI 4, Anthropic 2, Ollama / local 2 | 36 of 38 | LDL003 |
| **Concurrency and async** | 20 | 16 | Python 11, TypeScript 5, Rust 1 | OpenAI 2, Google 1 | 16 of 19 | - |
| **Observability and tracing** | 14 | 10 | Python 10, Go 2, Rust 1 | OpenAI 2, Anthropic 2, Google 1 | 10 of 12 | - |
| **Security** | 13 | 10 | Go 6, Python 4, Rust 1 | OpenAI 2, Anthropic 2, Google 2 | 8 of 9 | - |

1660 of 4,518 fixes (37%) land in the categories above. 2805 (62%) are **Not provider-facing**: they fix ordinary software in repositories that happen to call or wrap an LLM, in 632 repositories. 53 change documentation only.

Two categories are probably under-counted. **Errors, retries and limits** and **Parsing and validation** are small here because a fix that names a provider is drawn to **Provider API compatibility**; of the three hand-labelled errors fixes in the held-out 60, one was classified correctly and two as not provider-facing. Their real size is likely larger, and the counts above should not be read as their size.

## The named patterns

Specific shapes behind the categories, found by matching titles rather than diffs, so these counts are looser than the table above. Each is a mistake made independently by teams who never read each other's code.

| Pattern | Merged fixes | Repos | Rule |
| --- | --- | --- | --- |
| Defaults pointing at retired models | 141 | 86 | LDL007 |
| Unknown or unmapped finish / stop reasons | 103 | 43 | LDL014, LDL018 |
| Cache read and write tokens miscounted | 77 | 50 | LDL016 |
| Reasoning / thinking tokens missing from usage | 42 | 37 | LDL013 |
| Streamed parallel tool calls merged when the provider omits an index | 37 | 33 | LDL010 |
| Sampling parameters sent to Claude models that reject them | 29 | 21 | LDL001, LDL008 |
| Gemini responses with no content or blocked | 20 | 17 | LDL018 |
| Anthropic cumulative message_delta usage | 13 | 12 | LDL015 |
| Tool calls with empty or invalid JSON arguments | 10 | 9 | - *(no rule yet)* |

## What the distribution says

- The layer is not a Python problem. Of the 4,518 fixes, 1382 are in Python repositories, 1162 in Go, 680 in TypeScript, 205 in C# and 194 in Ruby. Tooling that only reads Python misses most of where these bugs live.
- The largest category is Provider API compatibility (594 fixes), followed by Streaming and tool calls (347). Provider API compatibility covers what a model accepts and what the response contains, and is where the classifier is most likely to put a fix that belongs elsewhere.
- Retired model defaults is the one category that is a calendar, not a coding mistake: it recurs on the providers' schedule, which is why the retirement feed exists as a separate project.
- No lint rule covers: RAG and vector stores, Observability and tracing, Concurrency and async, Security. A static model-id check cannot reach them.

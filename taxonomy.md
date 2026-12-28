# The bug taxonomy of the LLM integration layer

5,046 pull requests merged by upstream maintainers, in 773 repositories, each with code changes. Every one is a fix a maintainer accepted, so the sample is what the people who own the code agreed was wrong.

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
| **Provider API compatibility** | 638 | 139 | Python 214, Go 209, TypeScript 90 | Anthropic 167, OpenAI 142, Google 129 | 499 of 551 | LDL001, LDL002, LDL005, LDL008, LDL009, LDL012 |
| **Streaming and tool calls** | 367 | 106 | Go 137, Python 95, TypeScript 55 | OpenAI 94, Anthropic 62, Google 38 | 318 of 347 | LDL010, LDL011 |
| **Token usage and cost** | 246 | 104 | Python 96, Go 58, TypeScript 40 | Google 53, Anthropic 50, OpenAI 42 | 171 of 194 | LDL013, LDL015, LDL016 |
| **Retired model defaults** | 207 | 122 | Python 106, TypeScript 40, Go 33 | Anthropic 80, Google 59, OpenAI 49 | 109 of 131 | LDL007 |
| **RAG and vector stores** | 156 | 49 | Python 76, C# 25, Go 18 | OpenAI 11, Cohere 10, Google 10 | 119 of 139 | - |
| **Errors, retries and limits** | 77 | 47 | Python 33, Go 18, TypeScript 14 | Anthropic 11, OpenAI 10, Google 8 | 64 of 70 | LDL014, LDL017, LDL018 |
| **Parsing and validation** | 52 | 38 | Python 23, Go 14, TypeScript 6 | OpenAI 5, Anthropic 2, Ollama / local 2 | 43 of 46 | LDL003 |
| **Concurrency and async** | 22 | 18 | Python 13, TypeScript 5, Rust 1 | OpenAI 2, Google 1 | 18 of 21 | - |
| **Security** | 18 | 14 | Python 7, Go 6, Jupyter Notebook 1 | OpenAI 2, Anthropic 2, Google 2 | 12 of 13 | - |
| **Observability and tracing** | 14 | 10 | Python 10, Go 2, Rust 1 | OpenAI 2, Anthropic 2, Google 1 | 10 of 12 | - |

1797 of 5,046 fixes (36%) land in the categories above. 3192 (63%) are **Not provider-facing**: they fix ordinary software in repositories that happen to call or wrap an LLM, in 670 repositories. 57 change documentation only.

Two categories are probably under-counted. **Errors, retries and limits** and **Parsing and validation** are small here because a fix that names a provider is drawn to **Provider API compatibility**; of the three hand-labelled errors fixes in the held-out 60, one was classified correctly and two as not provider-facing. Their real size is likely larger, and the counts above should not be read as their size.

## The named patterns

Specific shapes behind the categories, found by matching titles rather than diffs, so these counts are looser than the table above. Each is a mistake made independently by teams who never read each other's code.

| Pattern | Merged fixes | Repos | Rule |
| --- | --- | --- | --- |
| Defaults pointing at retired models | 145 | 90 | LDL007 |
| Unknown or unmapped finish / stop reasons | 105 | 43 | LDL014, LDL018 |
| Cache read and write tokens miscounted | 82 | 53 | LDL016 |
| Reasoning / thinking tokens missing from usage | 44 | 39 | LDL013 |
| Streamed parallel tool calls merged when the provider omits an index | 39 | 35 | LDL010 |
| Sampling parameters sent to Claude models that reject them | 30 | 22 | LDL001, LDL008 |
| Gemini responses with no content or blocked | 20 | 17 | LDL018 |
| Anthropic cumulative message_delta usage | 14 | 13 | LDL015 |
| Tool calls with empty or invalid JSON arguments | 13 | 12 | - *(no rule yet)* |

## What the distribution says

- The layer is not a Python problem. Of the 5,046 fixes, 1570 are in Python repositories, 1251 in Go, 810 in TypeScript, 206 in C# and 207 in Ruby. Tooling that only reads Python misses most of where these bugs live.
- The largest category is Provider API compatibility (638 fixes), followed by Streaming and tool calls (367). Provider API compatibility covers what a model accepts and what the response contains, and is where the classifier is most likely to put a fix that belongs elsewhere.
- Retired model defaults is the one category that is a calendar, not a coding mistake: it recurs on the providers' schedule, which is why the retirement feed exists as a separate project.
- No lint rule covers: RAG and vector stores, Observability and tracing, Security, Concurrency and async. A static model-id check cannot reach them.

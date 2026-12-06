# Repository outlines and diagnostics

Enable `code_intelligence = true` at the top level of the trusted harness TOML.

Use `repo_map` with an optional project-relative directory, a search glob such as `!tests/**`, and an output budget of 256–8192 tokens. The parser extracts Python declarations and imports with the standard library. For JavaScript, TypeScript, Go, Rust and Java it uses an installed Tree-sitter grammar when available, with a line-based outline as fallback. Ranking favors modules imported by other files. File count, input size and output size are bounded. A partial outline carries the truncation flag.

Use `diagnostics` with a list of source files. The container copies the named inputs into scratch space, selects an installed checker and returns up to 30 diagnostics with project-relative locations. Checks can miss imports outside the selected files. The response reports the checkers used and whether the result is partial or unavailable.

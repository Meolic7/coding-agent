Fix resolve_settings(defaults, file_values, cli_values): CLI non-None values override file values, which override defaults. CLI None means unspecified. Do not mutate input dictionaries.

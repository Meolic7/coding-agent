def resolve_settings(defaults, file_values, cli_values):
    result = dict(file_values)
    result.update(cli_values)
    result.update(defaults)
    return result

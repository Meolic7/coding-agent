def resolve_settings(defaults, file_values, cli_values):
    result = dict(defaults)
    result.update(file_values)
    result.update({key: value for key, value in cli_values.items() if value is not None})
    return result

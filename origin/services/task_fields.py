"""Which columns of a task are heavy. No imports: every reader of task rows can use it."""

# The columns of a task that no list shows: its body, its custom field values, its links and the
# ids it mentions. They are most of a row's bytes, and reading thousands of rows with them is
# seconds of JSON parsing (MIP-3854).
TASK_BODY_FIELDS = ("content", "custom_field_values", "links", "mentioned_user_ids")

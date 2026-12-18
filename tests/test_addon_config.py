from pathlib import Path


def test_update_hour_schema_is_range_checked():
    """update_hour in the add-on schema must range-check the value."""
    config = (
        Path(__file__).resolve().parent.parent / "addon" / "config.yaml"
    ).read_text()
    lines = config.splitlines()
    schema_index = next(
        i for i, line in enumerate(lines) if line.strip() == "schema:"
    )
    update_hour_line = next(
        line
        for line in lines[schema_index + 1 :]
        if line.strip().startswith("update_hour:")
    )
    value = update_hour_line.split("update_hour:", 1)[1].strip()
    assert value == "int(-1,23)?"

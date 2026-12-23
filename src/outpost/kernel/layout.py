"""Names shared by the queue, core storage and live runner layout."""

DATABASE = "tasks.db"
MIRRORS = "mirrors"
GATEWAY = "gateway"
INITIALIZED = ".initialized"


def work_name(database_name: str, store_id: str) -> str:
    return f"{database_name}.work-{store_id}"


def work_glob(database_name: str) -> str:
    return f"{database_name}.work-*"

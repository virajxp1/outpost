"""Worker HTTP route shapes, and the size limit of every JSON request."""

JSON_LIMIT = 65536
_ROUTE = "/tasks/{number}/{session}/{action}"
TASK_PREFIX = _ROUTE.replace("{number}", "{number:int}").rsplit("{action}", 1)[0]


def task_path(number: int | str, session: str, action: str) -> str:
    return _ROUTE.format(number=number, session=session, action=action)

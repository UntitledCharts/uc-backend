from typing import Literal, get_args

Difficulty = Literal["other", "append", "master", "expert", "hard", "normal", "easy"]
DIFFICULTIES: tuple[str, ...] = get_args(Difficulty)

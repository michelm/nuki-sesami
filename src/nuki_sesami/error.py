class SesamiArgError(Exception):
    def __init__(self, arg: list[str]):
        super().__init__(f"Argument not specified: [{' | '.join(arg)}]")


class SesamiEnvError(Exception):
    def __init__(self, var: str):
        super().__init__(f"Environment variable not specified: [{var}]")

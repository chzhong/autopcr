class SkipError(Exception):
    pass

class AbortError(Exception):
    pass

class PanicError(Exception): 
    pass

class DatabaseUpdateError(PanicError):
    pass

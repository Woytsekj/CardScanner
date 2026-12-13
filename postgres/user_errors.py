"""Errors whose text is written for the person making the request."""


class UserInputError(ValueError):
    """A rejected request with a message that is safe to send back.

    Handlers return ``public_message`` for this type only. Any other exception
    is logged on the server and answered with a generic message.
    """

    def __init__(self, public_message: str) -> None:
        super().__init__(public_message)
        self.public_message = public_message

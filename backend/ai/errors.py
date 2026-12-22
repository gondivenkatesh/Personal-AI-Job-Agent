class AIServiceError(RuntimeError):
    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


def describe_provider_error(error: Exception) -> AIServiceError:
    from openai import (
        APIConnectionError,
        APIStatusError,
        AuthenticationError,
        OpenAIError,
        PermissionDeniedError,
        RateLimitError,
    )

    if isinstance(error, AuthenticationError):
        return AIServiceError(
            "Groq authentication failed. Check GROQ_API_KEY in the local .env file.",
        )
    if isinstance(error, PermissionDeniedError):
        return AIServiceError(
            "Groq denied access. Check the API key permissions and configured model.",
        )
    if isinstance(error, RateLimitError):
        return AIServiceError(
            "Groq rate limit or quota reached. Check the account limits and retry later.",
            retryable=True,
        )
    if isinstance(error, APIConnectionError):
        return AIServiceError(
            "Could not connect to Groq. Check network connectivity and retry.",
            retryable=True,
        )
    if isinstance(error, APIStatusError):
        status = error.status_code
        message = f"Groq returned HTTP {status}. Check model availability and API configuration."
        return AIServiceError(message, retryable=status >= 500 or status == 429)
    if isinstance(error, OpenAIError):
        return AIServiceError(
            "Groq request failed. Check the configured model and API request settings.",
        )
    return AIServiceError("Groq returned an unexpected response.")

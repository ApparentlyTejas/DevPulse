import type { ApiError } from "./client";

// The tail of a 429 message, using Retry-After when the server sent one.
export function retryAfterHint(err: ApiError): string {
  return err.retryAfterSeconds != null
    ? `Try again in ${err.retryAfterSeconds} seconds.`
    : "Try again shortly.";
}

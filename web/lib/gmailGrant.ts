/** Verify the Google grant before storing it as a working Gmail connection. */
export async function verifyGmailGrant(accessToken: string | null | undefined) {
  if (!accessToken) {
    throw new Error("Google did not return an access token. Please reconnect Gmail.");
  }

  const response = await fetch(
    "https://gmail.googleapis.com/gmail/v1/users/me/profile",
    {
      headers: { Authorization: `Bearer ${accessToken}` },
      cache: "no-store",
      signal: AbortSignal.timeout(15000),
    },
  );
  if (response.ok) return;

  const body = await response.json().catch(() => null);
  const reasons = body?.error?.errors?.map((item: { reason?: string }) => item.reason) ?? [];
  const details = body?.error?.details ?? [];
  if (
    response.status === 403 &&
    (reasons.includes("insufficientPermissions") ||
      details.some((item: { reason?: string }) => item.reason === "ACCESS_TOKEN_SCOPE_INSUFFICIENT"))
  ) {
    throw new Error(
      "Gmail access was not granted. Reconnect and select the permission to view your email messages and settings on Google's consent screen.",
    );
  }
  throw new Error(`Could not verify Gmail access (HTTP ${response.status}). Please try reconnecting.`);
}

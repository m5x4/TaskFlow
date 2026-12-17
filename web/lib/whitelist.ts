export const MAX_SENDERS = 100;
const ADDRESS = /^[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+$/;

export type ApprovedSender = {
  email: string;
  added_at: string;
  backfill_before: string | null;
};

export function parseSenderAddresses(input: string): string[] {
  if (input.length > 26000) throw new Error("Please add at most 100 addresses at a time.");
  const addresses = [...new Set(input.split(/[\s,;]+/).filter(Boolean).map((s) => s.toLowerCase()))];
  if (!addresses.length) throw new Error("Enter at least one email address.");
  if (addresses.length > MAX_SENDERS) throw new Error("You can approve up to 100 senders.");
  for (const address of addresses) {
    if (address.length > 254 || !ADDRESS.test(address)) {
      throw new Error(`Enter a full email address: ${address.slice(0, 80)}`);
    }
  }
  return addresses;
}

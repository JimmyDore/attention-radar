import * as radar from "./radar";

/** Snooze the current session for an hour, then open the one after. */
export default function Command() {
  return radar.hud(async () => {
    const snoozed = await radar.snoozeCurrent(3600);
    return `${snoozed}  ·  → ${await radar.next()}`;
  });
}

import { authenticationState } from "./authentication";

const DEMONSTRATION = "prototype-demo-unverified";
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

/** Who recorded a revision or comparison, in words. New records name the signed-in account by its id;
 * records imported from the earlier single-operator tool keep their original operator name. */
export function actorLabel(actor: string): string {
  if (actor === DEMONSTRATION) return `${actor} (archived demonstration identity)`;
  const self = authenticationState().userId;
  if (self && actor === self) return "you (this account)";
  if (UUID.test(actor)) return `account ${actor}`;
  return `${actor} (archived operator identity)`;
}

/** Stable-enough structural comparison for polled payloads. */

export function same_json(left, right) {
  if (left === right) return true;
  if (left === null || right === null || left === undefined || right === undefined) return false;

  try {
    return JSON.stringify(left) === JSON.stringify(right);
  } catch (error) {
    return false;
  }
}

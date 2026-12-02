/**
 * Move an overlay host to the document body.
 *
 * Overlays rendered inside the chat panel inherit its `overflow: hidden` clip and
 * stacking context, so WebKit clips fixed-position modals to the chat column and
 * paints them beneath the workbench. Re-parenting to the body lifts the overlay
 * into the root stacking context, where it covers the whole window.
 */
export function attach_overlay(element) {
  if (element.parentElement !== document.body) document.body.appendChild(element);
}

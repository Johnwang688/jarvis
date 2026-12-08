/** After a narrow view swaps its list and detail panes, move focus to `selector` if the swap hid
 *  the focused control and the target is shown. A wide view hides nothing, so nothing moves. */
export function focusAfterSwap(root: ParentNode | null | undefined, selector: string) {
  requestAnimationFrame(() => {
    const target = root?.querySelector<HTMLElement>(selector);
    const focused = document.activeElement;
    const lost = !(focused instanceof HTMLElement) || focused === document.body || focused.offsetParent === null;
    if (target && target.offsetParent !== null && lost) target.focus();
  });
}

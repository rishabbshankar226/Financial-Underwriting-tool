export function queryWorkspace<T extends Element>(selector: string): T | null {
  return document.querySelector<T>(selector);
}

export function activeWorkspaceElement(_element: Element): Element | null {
  return document.activeElement;
}

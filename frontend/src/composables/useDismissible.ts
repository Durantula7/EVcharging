import { onUnmounted, watch, type Ref } from 'vue';

export interface UseDismissibleOptions {
  open: Ref<boolean>;
  container: Ref<HTMLElement | undefined>;
  onDismiss: () => void;
  restoreFocusTo?: Ref<HTMLElement | undefined>;
  ignore?: Array<Ref<HTMLElement | undefined>>;
  closeOnEscape?: boolean;
  closeOnOutside?: boolean;
}

export function useDismissible(options: UseDismissibleOptions) {
  const closeOnEscape = options.closeOnEscape ?? true;
  const closeOnOutside = options.closeOnOutside ?? true;
  let previousFocus: HTMLElement | null = null;
  let listening = false;

  function isIgnoredTarget(target: Node): boolean {
    if (options.container.value?.contains(target)) return true;
    return Boolean(options.ignore?.some((refEl) => refEl.value?.contains(target)));
  }

  function onKeyDown(e: KeyboardEvent) {
    if (!options.open.value) return;
    if (closeOnEscape && e.key === 'Escape') {
      e.stopPropagation();
      options.onDismiss();
    }
  }

  function onOutsideInteraction(e: Event) {
    if (!options.open.value || !closeOnOutside) return;
    const target = e.target as Node | null;
    if (!target || isIgnoredTarget(target)) return;
    options.onDismiss();
  }

  function attach() {
    if (listening) return;
    listening = true;
    window.addEventListener('keydown', onKeyDown);
    document.addEventListener('mousedown', onOutsideInteraction);
    document.addEventListener('click', onOutsideInteraction);
  }

  function detach() {
    if (!listening) return;
    listening = false;
    window.removeEventListener('keydown', onKeyDown);
    document.removeEventListener('mousedown', onOutsideInteraction);
    document.removeEventListener('click', onOutsideInteraction);
  }

  watch(
    () => options.open.value,
    (isOpen, wasOpen) => {
      if (isOpen && !wasOpen) {
        previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
        attach();
        return;
      }
      if (!isOpen && wasOpen) {
        detach();
        const active = document.activeElement;
        const shouldRestore =
          !active ||
          active === document.body ||
          (active instanceof Node && options.container.value?.contains(active));
        if (shouldRestore) {
          const target = options.restoreFocusTo?.value ?? previousFocus;
          if (target && target.isConnected) {
            target.focus();
          }
        }
        previousFocus = null;
      }
    },
    { flush: 'post' },
  );

  onUnmounted(detach);
}

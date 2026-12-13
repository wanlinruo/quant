import { useEffect, useId, useRef, type ReactNode } from "react";

type Props = {
  title: string;
  closeLabel?: string;
  className?: string;
  /** 无表单输入时将初始焦点放到关闭按钮 */
  autoFocusClose?: boolean;
  onClose: () => void;
  children: ReactNode;
};

/** 侧边模态抽屉：基于原生 <dialog> + showModal()，自动具备 top-layer、Esc 关闭、背景 inert 与焦点归还。 */
export function DrawerDialog({ title, closeLabel = "关闭", className = "drawer", autoFocusClose, onClose, children }: Props) {
  const ref = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  const onCloseRef = useRef(onClose);
  useEffect(() => {
    onCloseRef.current = onClose;
  });

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    if (!el.open) {
      if (typeof el.showModal === "function") el.showModal();
      else el.setAttribute("open", "");
    }
    const handleClose = () => onCloseRef.current();
    el.addEventListener("close", handleClose);

    // Safari 尚未支持 closedby="any" 时的点击遮罩关闭兜底
    let cleanupBackdrop: (() => void) | undefined;
    if (!("closedBy" in HTMLDialogElement.prototype)) {
      const outside = (e: PointerEvent) => {
        const r = el.getBoundingClientRect();
        return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
      };
      let pressedOutside = false;
      const onDown = (e: PointerEvent) => { pressedOutside = outside(e); };
      const onUp = (e: PointerEvent) => {
        if (pressedOutside && outside(e)) {
          if (typeof el.close === "function") el.close();
          else onCloseRef.current();
        }
      };
      el.addEventListener("pointerdown", onDown);
      el.addEventListener("pointerup", onUp);
      cleanupBackdrop = () => {
        el.removeEventListener("pointerdown", onDown);
        el.removeEventListener("pointerup", onUp);
      };
    }

    return () => {
      el.removeEventListener("close", handleClose);
      cleanupBackdrop?.();
      if (el.open && typeof el.close === "function") el.close();
    };
  }, []);

  function requestClose() {
    const el = ref.current;
    if (el?.open && typeof el.close === "function") el.close();
    else onClose();
  }

  return (
    <dialog
      ref={ref}
      className={className}
      aria-labelledby={titleId}
      {...({ closedby: "any" } as Record<string, string>)}
    >
      <div className="panel-h">
        <h1 id={titleId} className="drawer-title">{title}</h1>
        <button type="button" className="btn2" autoFocus={autoFocusClose} onClick={requestClose}>
          {closeLabel}
        </button>
      </div>
      {children}
    </dialog>
  );
}

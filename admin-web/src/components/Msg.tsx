/** 行内消息条（错误/成功） */
export function Msg({ text, ok }: { text: string; ok?: boolean }) {
  if (!text) return null;
  return <div className={`msg ${ok ? "ok" : "err"}`}>{text}</div>;
}

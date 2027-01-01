export default function Message({ title, detail, tone = "neutral" }) {
  return (
    <div className={`message message-${tone}`} role={tone === "error" ? "alert" : "status"}>
      <strong>{title}</strong>
      {detail && <p>{detail}</p>}
    </div>
  );
}

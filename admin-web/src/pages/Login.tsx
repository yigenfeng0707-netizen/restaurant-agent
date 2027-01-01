import { useState } from "react";
import { bind2fa, changePassword, fetch2faQr, fetchMe, login } from "../api/auth";
import type { LoginBody } from "../api/auth";
import type { MeInfo } from "../api/types";
import { Msg } from "../components/Msg";

type Step =
  | { kind: "creds" }
  | { kind: "pwd_change"; challenge: string }
  | { kind: "bind_totp"; challenge: string; secret: string; qr: string }
  | { kind: "recovery_codes"; codes: string[] }
  | { kind: "2fa"; challenge: string };

function errText(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

export interface LoginProps {
  onLoggedIn: (me: MeInfo) => void;
}

/** 登录状态机：账号口令 → 首登改密 → 2FA 绑定(二维码/恢复码) → 2FA 登录(动态码/恢复码) */
export function Login({ onLoggedIn }: LoginProps) {
  const [step, setStep] = useState<Step>({ kind: "creds" });
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [totp, setTotp] = useState("");
  const [recoveryCode, setRecoveryCode] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [bindCode, setBindCode] = useState("");
  const [error, setError] = useState("");
  const [ok, setOk] = useState("");
  const [busy, setBusy] = useState(false);

  async function finishLogin() {
    const me = await fetchMe();
    onLoggedIn(me);
  }

  async function submitCreds() {
    setBusy(true);
    setError("");
    setOk("");
    try {
      const res = await login({ phone_mac: username.trim(), password });
      if ("access_token" in res) {
        await finishLogin();
        return;
      }
      if (res.status === "password_change_required") {
        setStep({ kind: "pwd_change", challenge: res.challenge });
        setOk("请先修改初始密码");
        return;
      }
      if (res.status === "bind_totp_required") {
        setStep({ kind: "bind_totp", challenge: res.challenge, secret: res.totp_secret ?? "", qr: "" });
        setOk("请扫码并输入动态码完成绑定");
        try {
          const q = await fetch2faQr(res.challenge);
          setStep((prev) =>
            prev.kind === "bind_totp" ? { ...prev, qr: q.qr_data_uri ?? "" } : prev,
          );
        } catch (e) {
          setError(errText(e));
        }
        return;
      }
      if (res.status === "2fa_required") {
        setStep({ kind: "2fa", challenge: res.challenge });
        setOk("该账号已启用 2FA，请输入动态码或恢复码");
        return;
      }
      setError("登录响应异常");
    } catch (e) {
      setError(errText(e));
    } finally {
      setBusy(false);
    }
  }

  async function submitPwdChange(challenge: string) {
    setBusy(true);
    setError("");
    setOk("");
    try {
      await changePassword(challenge, newPassword);
      setStep({ kind: "creds" });
      setPassword("");
      setNewPassword("");
      setOk("密码已修改，请用新密码登录");
    } catch (e) {
      setError(errText(e));
    } finally {
      setBusy(false);
    }
  }

  async function submitBind(challenge: string) {
    setBusy(true);
    setError("");
    setOk("");
    try {
      const r = await bind2fa(challenge, bindCode.trim());
      setStep({ kind: "recovery_codes", codes: r.recovery_codes ?? [] });
      setPassword("");
      setBindCode("");
      setOk("2FA 绑定成功，请保存恢复码后用新密码登录");
    } catch (e) {
      setError(errText(e));
    } finally {
      setBusy(false);
    }
  }

  async function submit2fa(challenge: string) {
    setBusy(true);
    setError("");
    setOk("");
    try {
      const body: LoginBody = { challenge };
      if (totp.trim()) body.totp = totp.trim();
      if (recoveryCode.trim()) body.recovery_code = recoveryCode.trim();
      const res = await login(body);
      if ("access_token" in res) {
        await finishLogin();
        return;
      }
      setError("登录失败");
    } catch (e) {
      setError(errText(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div id="login">
      <h1>餐饮小门店智能体</h1>
      <div className="sub">管理后台 · 账号密码登录</div>

      {step.kind === "creds" && (
        <>
          <label htmlFor="lg-user">登录名（phone_mac）</label>
          <input
            id="lg-user"
            autoComplete="username"
            placeholder="请输入登录名"
            value={username}
            onChange={(e) => setUsername(e.target.value)}
          />
          <label htmlFor="lg-pass">密码</label>
          <input
            id="lg-pass"
            type="password"
            autoComplete="current-password"
            placeholder="请输入密码"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") void submitCreds();
            }}
          />
        </>
      )}

      {step.kind === "pwd_change" && (
        <>
          <div className="msg ok">首次登录需修改初始密码（至少 12 位）。</div>
          <label htmlFor="lg-newpass">新密码</label>
          <input
            id="lg-newpass"
            type="password"
            autoComplete="new-password"
            placeholder="至少 12 位"
            value={newPassword}
            onChange={(e) => setNewPassword(e.target.value)}
          />
          <button
            className="ghost block"
            disabled={busy}
            onClick={() => void submitPwdChange(step.challenge)}
          >
            确认修改
          </button>
        </>
      )}

      {step.kind === "bind_totp" && (
        <>
          <div className="msg ok">
            首次登录需绑定 2FA：用验证器 App 扫描下方二维码（或手动输入密钥），再输入动态码完成绑定。
          </div>
          <div className="qr-box">
            {step.qr ? <img className="qr" alt="2FA 绑定二维码" src={step.qr} /> : null}
          </div>
          <label htmlFor="lg-secret">密钥（Base32）</label>
          <input id="lg-secret" readOnly value={step.secret} />
          <label htmlFor="lg-bind-code">动态码</label>
          <input
            id="lg-bind-code"
            inputMode="numeric"
            placeholder="6 位动态码"
            value={bindCode}
            onChange={(e) => setBindCode(e.target.value)}
          />
          <button
            className="ghost block"
            disabled={busy}
            onClick={() => void submitBind(step.challenge)}
          >
            确认绑定
          </button>
        </>
      )}

      {step.kind === "recovery_codes" && (
        <>
          <div className="msg ok">
            请立即保存以下一次性恢复码（仅显示一次，每码仅可使用一次）：
          </div>
          <pre className="codes">{step.codes.join("\n")}</pre>
          <button className="block" onClick={() => setStep({ kind: "creds" })}>
            我已保存，去登录
          </button>
        </>
      )}

      {step.kind === "2fa" && (
        <>
          <label htmlFor="lg-totp">2FA 动态码（TOTP）</label>
          <input
            id="lg-totp"
            inputMode="numeric"
            placeholder="6 位动态码"
            value={totp}
            onChange={(e) => setTotp(e.target.value)}
          />
          <label htmlFor="lg-recovery-code">或使用一次性恢复码</label>
          <input
            id="lg-recovery-code"
            placeholder="恢复码（可选）"
            value={recoveryCode}
            onChange={(e) => setRecoveryCode(e.target.value)}
          />
          <button
            className="block"
            disabled={busy}
            onClick={() => void submit2fa(step.challenge)}
          >
            提交验证并登录
          </button>
        </>
      )}

      <Msg text={error} />
      <Msg text={ok} ok />

      {step.kind === "creds" && (
        <button className="block mt16" disabled={busy} onClick={() => void submitCreds()}>
          登 录
        </button>
      )}
    </div>
  );
}

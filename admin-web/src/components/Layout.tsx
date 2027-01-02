import { NavLink, Outlet } from "react-router-dom";
import { useSession } from "../auth/session";
import { Toast } from "./Toast";

const NAV = [
  { to: "/tenants", label: "租户与门店" },
  { to: "/kb", label: "知识库" },
  { to: "/scripts", label: "话术库" },
  { to: "/quota", label: "配额面板" },
  { to: "/cost", label: "成本报表" },
  { to: "/login-analytics", label: "登录行为" },
  { to: "/customer-profile", label: "顾客画像" },
  { to: "/assistant-feedback", label: "助手反馈" },
  { to: "/assistant-memories", label: "长期记忆" },
  { to: "/alerts", label: "监控告警" },
  { to: "/review-insights", label: "评价回复" },
  { to: "/audit", label: "审计日志" },
  { to: "/gray", label: "灰度门店" },
];

export function Layout() {
  const { me, logout } = useSession();
  return (
    <div id="app">
      <div id="top">
        <b>餐饮小门店智能体 · 管理后台</b>
        <span className="sp" />
        <span className="who">{me?.name || me?.phone_mac || "已登录"}</span>
        <button className="ghost dark" onClick={() => void logout()}>
          退出
        </button>
      </div>
      <div id="main">
        <nav id="nav">
          {NAV.map((n) => (
            <NavLink key={n.to} to={n.to} className={({ isActive }) => (isActive ? "on" : "")}>
              {n.label}
            </NavLink>
          ))}
        </nav>
        <div id="body">
          <Outlet />
        </div>
      </div>
      <Toast />
    </div>
  );
}

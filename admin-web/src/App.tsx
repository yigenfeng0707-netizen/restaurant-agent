import { HashRouter, Navigate, Route, Routes } from "react-router-dom";
import { useSession } from "./auth/session";
import { Layout } from "./components/Layout";
import { AssistantFeedback } from "./pages/AssistantFeedback";
import { AssistantMemories } from "./pages/AssistantMemories";
import { MonitoringAlerts } from "./pages/MonitoringAlerts";
import { AuditLogs } from "./pages/AuditLogs";
import { CostReport } from "./pages/CostReport";
import { CustomerProfile } from "./pages/CustomerProfile";
import { Gray } from "./pages/Gray";
import { KnowledgeBase } from "./pages/KnowledgeBase";
import { Login } from "./pages/Login";
import { LoginAnalytics } from "./pages/LoginAnalytics";
import { Quota } from "./pages/Quota";
import { ReviewInsightsPage } from "./pages/ReviewInsights";
import { Scripts } from "./pages/Scripts";
import { Tenants } from "./pages/Tenants";

export function App() {
  const session = useSession();

  if (session.status === "loading") return <div className="empty">加载中…</div>;

  if (session.status === "anon") {
    return <Login onLoggedIn={session.markAuthed} />;
  }

  return (
    <HashRouter>
      <Routes>
        <Route element={<Layout />}>
          <Route path="/" element={<Navigate to="/tenants" replace />} />
          <Route path="/tenants" element={<Tenants />} />
          <Route path="/kb" element={<KnowledgeBase />} />
          <Route path="/scripts" element={<Scripts />} />
          <Route path="/quota" element={<Quota />} />
          <Route path="/cost" element={<CostReport />} />
          <Route path="/login-analytics" element={<LoginAnalytics />} />
          <Route path="/customer-profile" element={<CustomerProfile />} />
          <Route path="/assistant-feedback" element={<AssistantFeedback />} />
          <Route path="/assistant-memories" element={<AssistantMemories />} />
          <Route path="/alerts" element={<MonitoringAlerts />} />
          <Route path="/review-insights" element={<ReviewInsightsPage />} />
          <Route path="/audit" element={<AuditLogs />} />
          <Route path="/gray" element={<Gray />} />
          <Route path="*" element={<Navigate to="/tenants" replace />} />
        </Route>
      </Routes>
    </HashRouter>
  );
}

import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import "./index.css";
import App from "./App";
import AnswerBankPage from "./AnswerBankPage";

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    {window.location.pathname.startsWith("/answer-bank") ? <AnswerBankPage /> : <App />}
  </StrictMode>
);

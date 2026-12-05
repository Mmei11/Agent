/**
 * 统一品牌矢量 Logo（医疗十字 × AI 智慧星芒融合图形）。
 * 可直接用于顶部/侧边栏 brand-mark、对话 Agent 头像及空白页徽标。
 */
export default function BrandLogo({ size = 20 }) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      aria-hidden="true"
      style={{ display: "block" }}
    >
      <path
        d="M12 3.2C13.2 3.2 14.0 5.6 14.3 8.3C14.7 8.7 15.3 9.3 15.7 9.7C18.4 10.0 20.8 10.8 20.8 12C20.8 13.2 18.4 14.0 15.7 14.3C15.3 14.7 14.7 15.3 14.3 15.7C14.0 18.4 13.2 20.8 12 20.8C10.8 20.8 10.0 18.4 9.7 15.7C9.3 15.3 8.7 14.7 8.3 14.3C5.6 14.0 3.2 13.2 3.2 12C3.2 10.8 5.6 10.0 8.3 9.7C8.7 9.3 9.3 8.7 9.7 8.3C10.0 5.6 10.8 3.2 12 3.2Z"
        fill="currentColor"
      />
      <circle cx="12" cy="12" r="2.2" fill="#B9502A" />
    </svg>
  );
}

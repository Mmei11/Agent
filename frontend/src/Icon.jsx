const paths = {
  plus: "M12 5v14M5 12h14",
  up: "M12 20V4m-7 7 7-7 7 7",
  down: "M12 4v16m-7-7 7 7 7-7",
  arrow: "M5 19 18 6M7 6h11v11",
  search: "M17 17l4 4M18 10.5a7.5 7.5 0 1 1-15 0 7.5 7.5 0 0 1 15 0Z",
  deep_search:
    "M16.5 16.5 21 21M19 11a8 8 0 1 1-16 0 8 8 0 0 1 16 0ZM3 11h16M11 3c-4.5 4-4.5 12 0 16 4.5-4 4.5-12 0-16Z",
  health_qa:
    "M20.5 12.5c-1.7 3.2-6 6.4-8.5 8-2.5-1.6-6.8-4.8-8.5-8C-.7 4.6 7 1 12 6.5 17 1 24.7 4.6 20.5 12.5ZM3.5 12h5L10 9l3 6 1.5-3h3",
  report:
    "M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8l-6-6Zm0 0v6h6M8 12h8m-8 4h5",
  drug: "M4 12.5 12.5 4a5.3 5.3 0 0 1 7.5 7.5L11.5 20A5.3 5.3 0 1 1 4 12.5ZM8.25 8.25l7.5 7.5",
  image:
    "M6 4h12q3 0 3 3v10q0 3-3 3H6q-3 0-3-3V7q0-3 3-3ZM3 17l5-5 4 4 4-5 5 5M10 9a1 1 0 1 1-2 0 1 1 0 1 1 2 0Z",
  upload: "M4 15v4q0 2 2 2h12q2 0 2-2v-4M12 16V3M7 8l5-5 5 5",
  history: "M3 12a9 9 0 1 0 2.4-6.1L3 8m0-5v5h5m4-1v5l3 2",
  chat: "M21 11.5a9 8.5 0 0 1-12.7 7.8L3 21l1.6-4.7A9 8.5 0 1 1 21 11.5Z",
  shield: "M12 2 4 5v6c0 5.6 4.5 9.4 8 11 3.5-1.6 8-5.4 8-11V5ZM8.5 11.5l2.5 2.6 4.7-5",
  mail: "M5 4h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2Zm-2 2 9 7 9-7",
  logout: "M10 4H5a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h5m0-8h11m-5-5 5 5-5 5",
  refresh: "M3 10a9 9 0 0 1 15.5-4L21 9m-5 0h5V4M21 14a9 9 0 0 1-15.5 4L3 15m5 0H3v5",
  moon: "M21 14.5A9.5 9.5 0 0 1 9.5 3 9.5 9.5 0 1 0 21 14.5ZM16 3v6m-3-3h6",
  pulse: "M2 12h5l3-9 4 18 3-9h5",
  leaf: "M5 19C-.5 4 14 7 20 3c1 12-5 20-15 16Zm-2 3 12-12",
  book: "M12 6C9 4 5 4 2 5v14c4-1 7-1 10 1 3-2 6-2 10-1V5c-3-1-7-1-10 1Zm0 0v14",
  branch:
    "M6 3v13m0 0a3 3 0 1 0 0 6 3 3 0 0 0 0-6ZM18 8a3 3 0 1 0 0-6 3 3 0 0 0 0 6Zm0 0c0 8-12 2-12 10",
  sort: "M7 20V4L3 8m4-4 4 4m6-4v16l-4-4m4 4 4-4",
  chevron: "m7 10 5 5 5-5",
};

export default function Icon({ name, size = 18 }) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.75"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <path d={paths[name]} />
    </svg>
  );
}

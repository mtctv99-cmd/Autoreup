/** @type {import('tailwindcss').Config} */
export default {
  content: [
    "./index.html",
    "./src/**/*.{js,ts,jsx,tsx}",
  ],
  theme: {
    extend: {
      colors: {
        background: '#F9FAFB', // Nền cực nhạt, giống OmniRoute
        surface: '#FFFFFF', // Màu của các card
        primary: {
          DEFAULT: '#F43F5E', // Màu san hô (Rose-500)
          50: '#FFF1F2', // Hồng cực nhạt để hover
          100: '#FFE4E6',
        },
        sidebar: '#F9FAFB', // Nền của sidebar (có thể đổi thành #111827 cho darkmode sau này)
      },
      fontFamily: {
        sans: ['Inter', 'system-ui', 'sans-serif'],
      },
      boxShadow: {
        'soft': '0 4px 6px -1px rgba(0, 0, 0, 0.05), 0 2px 4px -1px rgba(0, 0, 0, 0.03)',
        'card': '0 1px 3px 0 rgba(0, 0, 0, 0.05), 0 1px 2px 0 rgba(0, 0, 0, 0.03)',
      }
    },
  },
  plugins: [],
}

/** @type {import('tailwindcss').Config} */
// Compila con:  npm run build:css   (o el ejecutable standalone de Tailwind, ver README de diseño en static_src/)
module.exports = {
  // Las clases que se usan en plantillas y en Python (ej: SLA_TONE_CLASSES en models.py)
  content: ["./templates/**/*.html", "./tickets/**/*.py"],
  theme: {
    extend: {
      colors: {
        brand: {
          50: "#eef2ff", 100: "#e0e7ff", 200: "#c7d2fe", 300: "#a5b4fc", 400: "#818cf8",
          500: "#6366f1", 600: "#4f46e5", 700: "#4338ca", 800: "#3730a3", 900: "#312e81", 950: "#1e1b4b",
        },
      },
      fontFamily: {
        sans: ["Inter", "ui-sans-serif", "system-ui", "sans-serif"],
        mono: ['"JetBrains Mono"', "ui-monospace", "monospace"],
      },
    },
  },
  plugins: [],
};

import type { Config } from 'tailwindcss'

export default {
  content: ['./index.html', './src/**/*.{ts,tsx}'],
  theme: {
    extend: {
      colors: {
        ink: '#0f172a',
        canvas: '#f8fafc',
        brand: '#0f766e',
      },
    },
  },
  plugins: [],
} satisfies Config

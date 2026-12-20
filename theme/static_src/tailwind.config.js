/** @type {import('tailwindcss').Config} */
module.exports = {
  content: [
    // Templates
    '../../templates/**/*.html',
    '../../**/templates/**/*.html',
    // Theme
    './src/**/*.css',
  ],
  theme: {
    extend: {
      colors: {
        // White-label overridable via CSS custom properties
        brand: {
          primary: 'var(--primary, #B0D235)',
          'primary-hover': 'var(--primary-hover, #A3C42D)',
          secondary: 'var(--text-primary, #111310)',
        },
      },
    },
  },
  plugins: [],
}

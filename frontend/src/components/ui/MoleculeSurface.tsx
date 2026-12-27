import type { HTMLAttributes } from 'react'

/** 悬浮预览与展开行放大层共用外观，避免阴影和圆角偏离。 */
export function MoleculeSurface({ className = '', ...props }: HTMLAttributes<HTMLDivElement>) {
  return (
    <div
      className={`rounded-xl bg-white dark:bg-[#121212] shadow-[0_8px_30px_rgb(0,0,0,0.08)] dark:shadow-[0_10px_40px_rgba(0,0,0,0.6)] ${className}`}
      {...props}
    />
  )
}

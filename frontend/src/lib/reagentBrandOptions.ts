import { reagentBrandAPI, type ReagentBrandItem } from '@/api/client'
import type { AutocompleteOption } from '@/components/ui/AutoComplete'

export const REAGENT_BRAND_OPTIONS_LIMIT = 500
export const REAGENT_BRAND_OPTIONS_QUERY_KEY = ['reagent-brands', 'options'] as const

export function toReagentBrandOptions(brands: (Pick<ReagentBrandItem, 'name'> | string)[]): AutocompleteOption[] {
  return brands.map((brand) => {
    // 旧后端会忽略 names_only，仍返回完整 DTO。
    const name = typeof brand === 'string' ? brand : brand.name
    return { label: name, value: name }
  })
}

export function getReagentBrandOptionsQueryOptions() {
  return {
    queryKey: REAGENT_BRAND_OPTIONS_QUERY_KEY,
    queryFn: async () => {
      const response = await reagentBrandAPI.names(REAGENT_BRAND_OPTIONS_LIMIT)
      return toReagentBrandOptions(response.data.data)
    },
    staleTime: 5 * 60 * 1000,
  }
}

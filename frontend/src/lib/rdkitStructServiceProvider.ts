import {
  ChemicalMimeType,
  KetSerializer,
  MolSerializer,
  type AromatizeData,
  type AromatizeResult,
  type CalculateCipData,
  type CalculateCipResult,
  type CalculateData,
  type CalculateMacromoleculePropertiesResult,
  type CalculateResult,
  type CheckData,
  type CheckResult,
  type CleanData,
  type CleanResult,
  type ConvertData,
  type ConvertResult,
  type DearomatizeData,
  type DearomatizeResult,
  type ExplicitHydrogensData,
  type ExplicitHydrogensResult,
  type InfoResult,
  type LayoutData,
  type LayoutResult,
  type RecognizeResult,
  type StructService,
  type StructServiceOptions,
  type StructServiceProvider,
} from 'ketcher-core'
import { api } from '@/api/client'
import { getApiErrorMessage } from '@/lib/validationSchemas'

type KetcherStructResponse = {
  struct: string
  format: string
}

type ConvertedInput = {
  molblock: string
  isEmpty: boolean
}

type StructTransformPayload = {
  struct: string
  output_format: ChemicalMimeType
  input_format?: ChemicalMimeType
}

const UNSUPPORTED_MESSAGE = '当前轻量模式不支持此功能'

function ketToMolblock(rawStruct: string): ConvertedInput {
  if (!rawStruct || !rawStruct.trim()) {
    return { molblock: '', isEmpty: true }
  }
  if (!rawStruct.trimStart().startsWith('{')) {
    return { molblock: rawStruct, isEmpty: false }
  }
  const struct = new KetSerializer().deserialize(rawStruct)
  if (struct.atoms.size === 0) {
    return { molblock: '', isEmpty: true }
  }
  return { molblock: new MolSerializer().serialize(struct), isEmpty: false }
}

function molblockToKet(molblock: string): string {
  if (!molblock || !molblock.trim()) {
    return ''
  }
  const struct = new MolSerializer().deserialize(molblock)
  return new KetSerializer().serialize(struct)
}

function formatStructOutput(
  molblock: string,
  outputFormat: ChemicalMimeType,
): { struct: string; format: ChemicalMimeType } {
  if (outputFormat === ChemicalMimeType.KET) {
    return { struct: molblockToKet(molblock), format: ChemicalMimeType.KET }
  }
  return { struct: molblock, format: outputFormat }
}

function resolveInputFormat(
  data: { input_format?: ChemicalMimeType },
  options?: StructServiceOptions,
): string | null {
  if (data.input_format) return data.input_format
  const optionFormat = options?.['input-format']
  return typeof optionFormat === 'string' && optionFormat ? optionFormat : null
}

async function postKetcher<T>(endpoint: string, body: Record<string, unknown>): Promise<T> {
  try {
    const response = await api.post<T>(endpoint, body)
    return response.data
  } catch (error) {
    throw new Error(getApiErrorMessage(error, '结构处理失败'))
  }
}

class RdkitStructService implements StructService {
  addKetcherId(): void {
    // Backend RDKit service is stateless per request.
  }

  async info(): Promise<InfoResult> {
    return {
      indigoVersion: 'rdkit-backend',
      imagoVersions: [],
      isAvailable: true,
    }
  }

  private async postStructTransform(
    endpoint: string,
    data: StructTransformPayload,
    options?: StructServiceOptions,
    extra?: Record<string, unknown>,
  ): Promise<{ struct: string; format: ChemicalMimeType }> {
    const input = ketToMolblock(data.struct)
    if (input.isEmpty) {
      return { struct: '', format: data.output_format }
    }
    const result = await postKetcher<KetcherStructResponse>(endpoint, {
      struct: input.molblock,
      input_format: resolveInputFormat(data, options),
      ...extra,
    })
    return formatStructOutput(result.struct, data.output_format)
  }

  async convert(data: ConvertData, options?: StructServiceOptions): Promise<ConvertResult> {
    return this.postStructTransform('/chem/ketcher/convert', data, options, {
      output_format: data.output_format,
      options: options ?? null,
    })
  }

  async layout(data: LayoutData, options?: StructServiceOptions): Promise<LayoutResult> {
    return this.postStructTransform('/chem/ketcher/layout', data, options)
  }

  async clean(data: CleanData, options?: StructServiceOptions): Promise<CleanResult> {
    return this.layout(data, options)
  }

  async aromatize(data: AromatizeData, options?: StructServiceOptions): Promise<AromatizeResult> {
    return this.postStructTransform('/chem/ketcher/aromatize', data, options)
  }

  async dearomatize(
    data: DearomatizeData,
    options?: StructServiceOptions,
  ): Promise<DearomatizeResult> {
    return this.postStructTransform('/chem/ketcher/dearomatize', data, options)
  }

  async calculateCip(data: CalculateCipData): Promise<CalculateCipResult> {
    return { struct: data.struct, format: data.output_format }
  }

  async automap(): Promise<never> {
    throw new Error(UNSUPPORTED_MESSAGE)
  }

  async check(data: CheckData): Promise<CheckResult> {
    const input = ketToMolblock(data.struct)
    if (input.isEmpty) return {}
    return postKetcher<CheckResult>('/chem/ketcher/check', { struct: input.molblock })
  }

  async calculate(data: CalculateData): Promise<CalculateResult> {
    const input = ketToMolblock(data.struct)
    if (input.isEmpty) {
      return {
        gross: '',
        'molecular-weight': 0,
        'monoisotopic-mass': 0,
        'most-abundant-mass': 0,
        'mass-composition': '',
      }
    }
    return postKetcher<CalculateResult>('/chem/ketcher/calculate', { struct: input.molblock })
  }

  async recognize(): Promise<RecognizeResult> {
    throw new Error(UNSUPPORTED_MESSAGE)
  }

  async getInChIKey(struct: string): Promise<string> {
    const input = ketToMolblock(struct)
    if (input.isEmpty) return ''
    const result = await postKetcher<{ inchikey: string }>('/chem/ketcher/inchikey', {
      struct: input.molblock,
    })
    return result.inchikey
  }

  async generateImageAsBase64(): Promise<string> {
    throw new Error(UNSUPPORTED_MESSAGE)
  }

  async toggleExplicitHydrogens(
    data: ExplicitHydrogensData,
    options?: StructServiceOptions,
  ): Promise<ExplicitHydrogensResult> {
    return this.postStructTransform('/chem/ketcher/toggle-hydrogens', data, options, {
      mode: data.mode ?? 'auto',
    })
  }

  async calculateMacromoleculeProperties(): Promise<CalculateMacromoleculePropertiesResult> {
    throw new Error(UNSUPPORTED_MESSAGE)
  }
}

export class RdkitStructServiceProvider implements StructServiceProvider {
  readonly mode = 'remote' as const

  createStructService(): StructService {
    return new RdkitStructService()
  }
}

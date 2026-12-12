/**
 * 制品类型定义
 *
 * 定义 Artifact 及其类型枚举，对应后端 artifacts 模块的数据结构。
 */

/** 制品类型 */
export type ArtifactType =
  | 'text'
  | 'image'
  | 'video'
  | 'code'
  | 'document'
  | 'data'
  | 'composite'

/** 制品 */
export interface Artifact {
  id: string
  taskId: string
  title: string
  artifactType: ArtifactType
  content: string
  filePath?: string
  version: number
  parentArtifactId?: string
  // eslint-disable-next-line @typescript-eslint/no-explicit-any -- 后端制品 metadata 为自由形态 JSON，原样透传
  metadata: Record<string, any>
  createdAt: string
  updatedAt: string
}

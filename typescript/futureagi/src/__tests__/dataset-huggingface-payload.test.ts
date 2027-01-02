import { Dataset } from '../datasets/dataset';
import { DatasetConfig, HuggingfaceDatasetConfig } from '../datasets/types';

describe('Dataset HuggingFace creation payload', () => {
    test('sends name instead of new_dataset_name to create-dataset-from-huggingface', async () => {
        const dataset = new Dataset({
            fiApiKey: 'test-key',
            fiSecretKey: 'test-secret',
            fiBaseUrl: 'https://api.example.invalid',
            datasetConfig: {
                name: 'hf-probe-dataset',
                model_type: 'GenerativeLLM',
            } as DatasetConfig,
        });

        const requestSpy = jest
            .spyOn(dataset as any, 'request')
            .mockResolvedValue({ id: 'ds-1', name: 'hf-probe-dataset' });

        const hfConfig: HuggingfaceDatasetConfig = {
            name: 'glue',
            subset: 'sst2',
            split: 'train',
            num_rows: 10,
        };

        await dataset.create(hfConfig);

        expect(requestSpy).toHaveBeenCalledTimes(1);
        const sentConfig = requestSpy.mock.calls[0][0] as { json: Record<string, unknown> };
        expect(sentConfig.json).toEqual(
            expect.objectContaining({
                name: 'hf-probe-dataset',
                huggingface_dataset_name: 'glue',
                huggingface_dataset_config: 'sst2',
                huggingface_dataset_split: 'train',
                num_rows: 10,
            })
        );
        expect(sentConfig.json).not.toHaveProperty('new_dataset_name');
    });
});

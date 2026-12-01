import React from 'react';

interface ByokModalProps {
  isOpen: boolean;
  onClose: () => void;
  onSubmit: (key: string) => void;
}

const ByokModal: React.FC<ByokModalProps> = ({ isOpen, onClose, onSubmit }) => {
  const [key, setKey] = React.useState('');

  const handleSubmit = () => {
    onSubmit(key);
    onClose();
  };

  if (!isOpen) return null;

  return (
    <div className="fixed inset-0 bg-black bg-opacity-50 flex items-center justify-center">
      <div className="bg-secondary-color p-6 rounded-lg">
        <h2 className="text-xl font-bold mb-4">Enter Your Key</h2>
        <input
          type="text"
          value={key}
          onChange={(e) => setKey(e.target.value)}
          className="w-full p-2 mb-4 border rounded"
        />
        <div className="flex justify-end">
          <button
            onClick={onClose}
            className="mr-2 p-2 bg-gray-500 text-white rounded"
          >
            Cancel
          </button>
          <button
            onClick={handleSubmit}
            className="p-2 bg-accent-color text-white rounded"
          >
            Submit
          </button>
        </div>
      </div>
    </div>
  );
};

export default ByokModal;